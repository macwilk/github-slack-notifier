import logging
import sys
from datetime import UTC, datetime, timedelta

import httpx2

from github_slack_notifications.describe import describe
from github_slack_notifications.events import Event, EventKind, Link, PullRef
from github_slack_notifications.github import FETCH_ERRORS, GitHub, Notification
from github_slack_notifications.merge import ready_to_merge
from github_slack_notifications.slack import Slack, SlackError, compose, escape
from github_slack_notifications.state import State
lazy from github_slack_notifications.settings import Settings

logger = logging.getLogger(__name__)

# Each poll reaches this far behind the last one, because GitHub can surface a notification a little after
# its updated_at.
POLL_OVERLAP = timedelta(minutes=5)
FIRST_POLL_LOOKBACK = timedelta(minutes=15)
# How long polling can keep failing, like after the token expires, before the channel hears about it.
ALERT_AFTER = timedelta(minutes=15)
RETRY_AFTER_FAILURE = timedelta(minutes=1)
CI_KINDS = frozenset({EventKind.CI_FAILED, EventKind.CI_RUNNING, EventKind.CI_PASSED})


class Forwarder:
    def __init__(
        self,
        settings: Settings,
        *,
        dry_run: bool = False,
        lookback: timedelta = timedelta(0),
        transport: httpx2.BaseTransport | None = None,
    ) -> None:
        """Forward notifications from GitHub to Slack.

        A dry run prints what it would post and changes nothing. A lookback makes the first poll reach that far
        back instead of picking up where the last run stopped.
        """
        self.settings = settings
        self.github = GitHub(settings.github_token.get_secret_value(), transport=transport)
        self.slack = Slack(settings.slack_token.get_secret_value(), settings.slack, transport=transport)
        self.dry_run = dry_run
        self.lookback = lookback
        self.failing_since: datetime | None = None
        self.alerted = False

    def check_state_file(self) -> None:
        """Fail now if the state file can't be read and written, rather than resending everything each poll."""
        State.load(self.settings.state_file).save(self.settings.state_file)

    def poll(self) -> timedelta:
        """Forward what's new since the last poll and return how long to wait before the next."""
        state = State.load(self.settings.state_file)
        since, last_modified = self._poll_window(state)
        try:
            poll = self.github.poll(
                since, last_modified=last_modified, include_read=not self.settings.mute.already_read
            )
        except FETCH_ERRORS as err:
            self._polling_failed(err)
            raise
        self._polling_works()
        if poll.unchanged:
            return poll.interval

        fresh = [n for n in poll.notifications if self._is_new(n, state) and self._is_wanted(n)]
        if self.dry_run:
            for post in compose(self._events(fresh, state), batch=self.settings.batch):
                sys.stdout.write(f"{post.text}\n\n")
            return timedelta(0)
        if fresh:
            self._forward(fresh, state)
        state.polled_at, state.last_modified = poll.server_time, poll.last_modified
        state.handled = {n.id: n.updated_at for n in poll.notifications}
        state.save(self.settings.state_file)
        self.lookback = timedelta(0)
        return poll.interval

    def _poll_window(self, state: State) -> tuple[datetime, str]:
        """Return when to fetch notifications since, and the Last-Modified to send with the request."""
        if self.lookback:
            return datetime.now(UTC) - self.lookback, ""
        if state.polled_at is None:
            return datetime.now(UTC) - FIRST_POLL_LOOKBACK, ""
        return state.polled_at - POLL_OVERLAP, state.last_modified

    @staticmethod
    def _is_new(n: Notification, state: State) -> bool:
        handled = state.handled.get(n.id)
        return handled is None or n.updated_at > handled

    def _is_wanted(self, n: Notification) -> bool:
        muted_repos = {repo.lower() for repo in self.settings.mute.repos}
        return n.reason not in self.settings.mute.reasons and n.repository.full_name.lower() not in muted_repos

    def _forward(self, fresh: list[Notification], state: State) -> None:
        updated_at = {n.id: n.updated_at for n in fresh}
        posted: set[str] = set()
        # A retry after a failed post must fetch the rest again rather than get a 304 for an unchanged inbox.
        state.last_modified = ""
        for post in compose(self._events(fresh, state), batch=self.settings.batch):
            self.slack.post(post.text)
            for notification_id in post.notification_ids:
                state.handled[notification_id] = updated_at[notification_id]
                posted.add(notification_id)
            state.posted |= {e.group: e.state for e in post.events if e.group and e.state}
            # Saved after every post, so a failure further on can't make the next poll send this one again.
            state.save(self.settings.state_file)
            self._mark_read(post.notification_ids)
        logger.info("forwarded %d notifications", len(posted))
        # The rest needed no message, like a CI result already posted or an update after a merge.
        self._mark_read([n.id for n in fresh if n.id not in posted])

    def _events(self, fresh: list[Notification], state: State) -> list[Event]:
        """Describe the notifications in posting order, collapsing each group into its newest event."""
        events: dict[str, Event] = {}
        own_pulls: dict[PullRef, Link] = {}
        for n in sorted(fresh, key=lambda n: n.updated_at, reverse=not self.settings.oldest_first):
            described = describe(
                self.github,
                n,
                is_muted=self.settings.is_muted,
                ignored_checks=self.settings.ignored_checks(n.repository.full_name),
            )
            if described.own_pull is not None:
                own_pulls.setdefault(described.own_pull, Link(url=n.repository.html_url, text=n.repository.full_name))
            if (event := described.event) is None or self.settings.is_muted(event.kind):
                continue
            event.notification_ids.append(n.id)
            key = event.group or f"notification:{n.id}"
            if (earlier := events.get(key)) is None:
                events[key] = event
            elif self.settings.oldest_first:
                # The newer event replaces the older one and takes its later place in the order.
                event.notification_ids[:0] = earlier.notification_ids
                del events[key]
                events[key] = event
            else:
                earlier.notification_ids.append(n.id)
        for pull, repo in own_pulls.items():
            if ready := self._ready_to_merge(pull, repo):
                events[ready.group] = ready
        return [e for e in events.values() if not self._repeats(e, state)]

    def _ready_to_merge(self, pull: PullRef, repo: Link) -> Event | None:
        if self.settings.is_muted(EventKind.READY_TO_MERGE):
            return None
        try:
            return ready_to_merge(self.github, pull, repo)
        except FETCH_ERRORS as err:
            logger.warning("%s: checking whether it's ready to merge: %s", pull, err)
            return None

    def _repeats(self, e: Event, state: State) -> bool:
        """Whether e only repeats the state last posted for its group, which isn't worth posting again."""
        if not e.state or state.posted.get(e.group) != e.state:
            return False
        return e.kind is EventKind.READY_TO_MERGE or (e.kind in CI_KINDS and self.settings.ci_changes_only)

    def _mark_read(self, notification_ids: list[str]) -> None:
        if not self.settings.mark_read:
            return
        for notification_id in notification_ids:
            try:
                self.github.mark_read(notification_id)
            except FETCH_ERRORS as err:
                logger.warning("marking %s read: %s", notification_id, err)

    def _polling_failed(self, err: Exception) -> None:
        if self.dry_run:
            return
        self.failing_since = self.failing_since or datetime.now(UTC)
        if not self.alerted and datetime.now(UTC) - self.failing_since >= ALERT_AFTER:
            since = self.failing_since.strftime("%Y-%m-%d %H:%M UTC")
            self.alerted = self._alert(f":warning: Polling GitHub has failed since {since}\n{escape(str(err))}")

    def _polling_works(self) -> None:
        if self.alerted and not self.dry_run:
            self._alert(":large_green_circle: Polling GitHub works again")
        self.failing_since, self.alerted = None, False

    def _alert(self, text: str) -> bool:
        try:
            self.slack.post(text)
        except (SlackError, httpx2.HTTPError) as err:
            logger.warning("posting an alert: %s", err)
            return False
        return True

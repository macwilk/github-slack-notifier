import logging
import queue
import sys
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import cached_property
from typing import Self
lazy import threading
lazy from collections.abc import Callable

import httpx2
from pydantic import TypeAdapter, ValidationError

from github_slack_notifications.digest import due, local_date, review_digest
from github_slack_notifications.discover import Found, discover
from github_slack_notifications.events import NEEDS_THREADS, WITHDRAWS, EventKind
from github_slack_notifications.github import FETCH_ERRORS, GitHub, GitHubError, GitHubUnavailableError
from github_slack_notifications.inbox import read_inbox
from github_slack_notifications.push import PUSHED_KINDS, Push
from github_slack_notifications.slack import Sent, Slack, SlackError, SlackUnavailableError, escape, render, struck
from github_slack_notifications.state import Posted, State, StateError, ThreadState, Watch
from github_slack_notifications.threads import Node, fetch_issue, fetch_pull
from github_slack_notifications.updates import Rules, Viewer, asks_for, updates
from github_slack_notifications.watch import Lens, changed, details, look
lazy from github_slack_notifications.events import Event
lazy from github_slack_notifications.settings import Settings

logger = logging.getLogger(__name__)

# Each sync asks for timeline items a little before the last one seen, in case GitHub records one late.
SYNC_OVERLAP = timedelta(minutes=2)
FIRST_DISCOVERY = timedelta(days=7)
DISCOVERY_OVERLAP = timedelta(minutes=10)
# Open threads are fetched this often even when discovery sees no change, as a backstop.
REFRESH_EVERY = timedelta(minutes=30)
FORGET_CLOSED_AFTER = timedelta(days=2)
FORGET_UNSEEN_AFTER = timedelta(days=3)
# While GitHub is down, how often to check whether it's back.
PROBE_EVERY = 5.0
# A burst of push events, like several check suites finishing together, becomes one sync.
PUSH_SETTLE = 2.0
ALERT_AFTER = timedelta(minutes=15)
# What a cycle can fail with and still be worth trying again. Anything else is a bug and stops the process.
RECOVERABLE = (GitHubError, SlackError, StateError, httpx2.HTTPError, ValidationError, OSError)

TEAMS_QUERY = """
query Teams($login: String!) {
  viewer { organizations(first: 100) { nodes { teams(first: 100, userLogins: [$login]) { nodes { combinedSlug } } } } }
}
"""


class _Team(Node):
    combined_slug: str


class _Teams(Node):
    nodes: list[_Team]


class _Organization(Node):
    teams: _Teams


class _Organizations(Node):
    nodes: list[_Organization]


class _ViewerNode(Node):
    organizations: _Organizations


class _TeamsData(Node):
    viewer: _ViewerNode


_TEAMS = TypeAdapter(_TeamsData)


def _post_key(kind: EventKind, reviewer: str) -> str:
    """Key a post that can be taken back by its kind and whom it's for: you, or a team you're on."""
    return f"{kind}:{reviewer}"


def _repo_of(url: str) -> str:
    return "/".join(url.split("/")[3:5])


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Connections:
    github: GitHub
    slack: Slack
    clock: Callable[[], datetime] = utcnow

    @classmethod
    def to(cls, settings: Settings) -> Self:
        return cls(
            github=GitHub(settings.github_token.get_secret_value()),
            slack=Slack(settings.slack_token.get_secret_value(), settings.slack),
        )


class Engine:
    def __init__(
        self, settings: Settings, connections: Connections, *, dry_run: bool = False, lookback: timedelta = timedelta(0)
    ) -> None:
        """Forward what's new on GitHub to Slack.

        A dry run prints what it would post, starting from a lookback if given, and changes nothing.
        """
        self.settings = settings
        self.github = connections.github
        self.slack = connections.slack
        self.clock = connections.clock
        self.dry_run = dry_run
        self.lookback = lookback
        self.state = State() if dry_run else State.load(settings.state_file)
        self.news: queue.SimpleQueue[str] = queue.SimpleQueue()
        self.wanted = frozenset(settings.notify)
        self.asks = asks_for(self.wanted)
        self.push = Push(
            self.github,
            settings.github_token.get_secret_value(),
            self.news.put,
            enabled=settings.push and not dry_run and bool(self.wanted & PUSHED_KINDS),
        )
        self.rules = Rules(
            is_muted_author=settings.is_muted_author,
            ignored_checks=settings.ignored_checks,
            app_reactions_muted=settings.mute.app_reactions,
        )
        self.failing_since: datetime | None = None
        self.alerted = False

    @cached_property
    def viewer(self) -> Viewer:
        login = self.github.login
        try:
            orgs = self.github.graphql(TEAMS_QUERY, {"login": login}, _TEAMS).viewer.organizations.nodes
            teams = frozenset(team.combined_slug.lower() for org in orgs for team in org.teams.nodes)
        except GitHubUnavailableError:
            raise
        except FETCH_ERRORS as err:
            logger.warning("couldn't read your teams, so team mentions and requests won't count: %s", err)
            teams = frozenset()
        return Viewer(login=login, teams=teams)

    def run(self, stopping: threading.Event) -> None:
        """Sync once a minute and whenever push brings news, until stopped, riding out GitHub and Slack outages."""
        next_cycle = time.monotonic()
        try:
            while not stopping.is_set():
                pushed = self._news_until(next_cycle)
                if stopping.is_set():
                    break
                try:
                    if pushed and self.failing_since is None:
                        self.sync_pushed(pushed)
                    if time.monotonic() >= next_cycle:
                        next_cycle = time.monotonic() + self._attempt_cycle()
                except GitHubUnavailableError as err:
                    self._github_failing(err)
                    next_cycle = time.monotonic() + max(PROBE_EVERY, err.retry_after or 0)
                except RECOVERABLE as err:
                    logger.warning("sync failed: %s", err)
                    next_cycle = time.monotonic() + self.settings.sync_interval
                self.deliver()
        finally:
            self.push.stop()

    def wake(self) -> None:
        self.news.put("")

    def _news_until(self, deadline: float) -> set[str]:
        try:
            urls = {self.news.get(timeout=max(0.0, deadline - time.monotonic()))}
        except queue.Empty:
            return set()
        settled = time.monotonic() + PUSH_SETTLE
        while (left := settled - time.monotonic()) > 0:
            try:
                urls.add(self.news.get(timeout=left))
            except queue.Empty:
                break
        return urls - {""}

    def _attempt_cycle(self) -> float:
        if self.failing_since is not None and not self.github.healthy():
            return PROBE_EVERY
        self.cycle()
        self._github_working()
        return float(self.settings.sync_interval)

    def cycle(self) -> None:
        """Reconcile everything: the inbox, discovery, every thread with news, push subscriptions and the digest."""
        now = self.clock()
        _ = self.viewer
        silent = not self.state.bootstrapped and not self.lookback
        if self.lookback:
            new_since = now - self.lookback
        elif self.state.discovered_at is not None:
            new_since = self.state.discovered_at - DISCOVERY_OVERLAP
        else:
            new_since = now
        own_branches = {(_repo_of(url), t.head_ref) for url, t in self.state.threads.items() if t.mine and t.open}

        inbox = read_inbox(self.github, self.state, self.settings, own_branches, now)
        events = list(inbox.events)
        due_now: set[str] = set()
        if self.wanted & NEEDS_THREADS:
            since = self.state.discovered_at - DISCOVERY_OVERLAP if self.state.discovered_at else now - FIRST_DISCOVERY
            found = discover(self.github, since)
            surfaced = inbox.threads | set(found)
            due_now = self._due(found, inbox.threads, now)
            for url in due_now:
                events += self._sync(url, found.get(url), new_since, now, seen=url in surfaced)
            events += self._watch(now)
        self.state.discovered_at = now
        queued = self._queue(events, now, silent=silent)
        if due_now or queued:
            logger.info("synced %d threads, %d new events", len(due_now), queued)

        if not self.dry_run:
            self._forget(now)
            self.push.maintain(self._push_wanted(), self.state.subscriptions, now)
            self._review_digest(now)
            self.state.bootstrapped = True
            self.save()
            if self.settings.mark_read:
                self._mark_read(inbox.to_mark_read)

    def sync_pushed(self, urls: set[str]) -> None:
        now = self.clock()
        events: list[Event] = []
        for url in urls & set(self.state.threads):
            events += self._sync(url, None, now, now, seen=True)
        self._queue(events, now, silent=False)
        self.save()

    def _due(self, found: dict[str, Found], hinted: set[str], now: datetime) -> set[str]:
        due_now = set(hinted)
        due_now |= {
            url for url, f in found.items() if (t := self.state.threads.get(url)) is None or t.signature != f.signature
        }
        # Discovery vouches for what it found unchanged; the rest of the open threads are refreshed now and then.
        due_now |= {
            url
            for url, t in self.state.threads.items()
            if t.open and url not in found and (t.synced_at is None or now - t.synced_at > REFRESH_EVERY)
        }
        return due_now

    def _sync(self, url: str, found: Found | None, new_since: datetime, now: datetime, *, seen: bool) -> list[Event]:
        viewer = self.viewer
        previous = self.state.threads.get(url)
        # CI and pushed commits are only told on your own pull requests, so others' aren't asked for.
        asks = self.asks if previous is None or previous.mine else replace(self.asks, ci=False, commits=False)
        if previous is None:
            kind = found.typename if found else ("PullRequest" if "/pull/" in url else "Issue")
            previous = ThreadState(
                kind="PullRequest" if kind == "PullRequest" else "Issue", cursor=new_since, seen_at=now
            )
        since = previous.cursor - SYNC_OVERLAP
        try:
            if previous.kind == "PullRequest":
                thread = fetch_pull(self.github, url, since, viewer.login, asks)
            else:
                thread = fetch_issue(self.github, url, since, asks)
        except GitHubUnavailableError:
            raise
        except FETCH_ERRORS as err:
            logger.warning("couldn't sync %s, trying again next time: %s", url, err)
            return []
        if thread is None:
            self.state.threads.pop(url, None)
            return []
        events, state = updates(thread, previous, viewer, self.rules, now)
        if seen:
            state.seen_at = now
        if found is not None:
            state.signature = found.signature
        self.state.threads[url] = state
        return events

    def _watch(self, now: datetime) -> list[Event]:
        """Look for review threads resolved or unresolved, and reactions to your things, since the last look.

        The first look only takes stock. Looking back over a stretch with no last look takes in its reactions, but
        resolving leaves no time behind, so resolves before the first look are never told.
        """
        before = self.state.watch
        looking_back = before is None and bool(self.lookback)
        if looking_back:
            before = Watch()
        try:
            pulls = sorted(self._push_wanted())
            current = look(self.github, pulls, self.viewer.login, self.wanted)
            if before is None:
                self.state.watch = current
                return []
            changes = changed(before, current, unseen_count=looking_back)
            found = details(self.github, changes.ids) if changes.ids else []
        except GitHubUnavailableError:
            raise
        except FETCH_ERRORS as err:
            logger.warning("couldn't look for reactions and resolved threads, trying again next time: %s", err)
            return []
        lens = Lens(
            self.viewer,
            self.rules,
            changes.gained,
            now,
            since=now - self.lookback if looking_back else None,
        )
        events = lens.news(found)
        self.state.watch = current
        return events

    def _queue(self, events: list[Event], now: datetime, *, silent: bool) -> int:
        """Put events nobody has seen yet in the outbox, oldest first, and return how many went in."""
        queued = 0
        for e in sorted(events, key=lambda e: e.at):
            # What isn't wanted isn't remembered either: cursors and saved state already keep it from coming back.
            if e.id in self.state.delivered or e.kind not in self.wanted or self.settings.is_muted_repo(e.repo.text):
                continue
            self.state.delivered[e.id] = now
            if silent:
                continue
            self.state.outbox.append(e)
            queued += 1
        return queued

    def deliver(self) -> None:
        """Post the outbox in order, stopping at the first sign Slack is down, so nothing is lost or reordered."""
        while self.state.outbox:
            e = self.state.outbox[0]
            if self.dry_run:
                sys.stdout.write(f"{render(e).preview()}\n\n")
                self.state.outbox.pop(0)
                continue
            try:
                if e.kind in WITHDRAWS:
                    self._strike(e)
                    done = True
                else:
                    done = self._post(e)
            except SlackUnavailableError as err:
                logger.warning("Slack can't take posts right now, %d waiting: %s", len(self.state.outbox), err)
                return
            if done:
                self.state.outbox.pop(0)
                self.save()

    def _post(self, e: Event) -> bool:
        """Post an event, or return False when it has to be tried again."""
        thread = self.state.threads.get(e.thread) if self.settings.slack.threads and e.thread else None
        thread_ts = thread.slack_ts if thread else ""
        try:
            sent = self.slack.post(render(e), thread_ts=thread_ts, broadcast=self.settings.slack.broadcast)
        except SlackUnavailableError:
            raise
        except SlackError as err:
            if thread is not None and thread_ts:
                # The thread it belonged to is gone, so start a new one.
                thread.slack_ts = ""
                return False
            logger.warning("Slack refused a post, dropping it: %s", err)
            return True
        logger.info("posted %s: %s %s %s", e.kind, e.repo.text, e.subject.text, e.url)
        if thread is not None and not thread.slack_ts:
            thread.slack_ts = sent.ts
        if e.kind in WITHDRAWS.values() and (watched := self.state.threads.get(e.thread)):
            watched.posts[_post_key(e.kind, e.detail)] = Posted(channel=sent.channel, ts=sent.ts, event=e)
        return True

    def _strike(self, e: Event) -> None:
        """Strike out the post an event takes back, if it went up: nothing else was posted about that reviewer."""
        watched = self.state.threads.get(e.thread)
        key = _post_key(WITHDRAWS[e.kind], e.detail)
        if watched is None or (posted := watched.posts.get(key)) is None:
            return
        try:
            self.slack.update(Sent(channel=posted.channel, ts=posted.ts), struck(posted.event, e))
        except SlackUnavailableError:
            raise
        except SlackError as err:
            logger.warning("Slack refused to strike out %s: %s", posted.event.url, err)
        else:
            logger.info("struck out %s: %s %s", posted.event.kind, e.subject.text, e.url)
        del watched.posts[key]

    def save(self) -> None:
        if not self.dry_run:
            self.state.save(self.settings.state_file)

    def _push_wanted(self) -> set[str]:
        return {
            url
            for url, t in self.state.threads.items()
            if t.kind == "PullRequest" and t.open and (t.mine or t.reviewing)
        }

    def _review_digest(self, now: datetime) -> None:
        if EventKind.REVIEW_DIGEST not in self.wanted or not due(
            now, self.settings.digest, self.state.review_digest_sent_on
        ):
            return
        if (digest := review_digest(self.github, now)) is not None:
            self._queue([digest], now, silent=False)
        self.state.review_digest_sent_on = local_date(now, self.settings.digest)

    def _forget(self, now: datetime) -> None:
        self.state.threads = {
            url: t
            for url, t in self.state.threads.items()
            if now - t.seen_at < (FORGET_UNSEEN_AFTER if t.open else FORGET_CLOSED_AFTER)
        }
        self.state.forget_old(now)

    def _mark_read(self, notification_ids: list[str]) -> None:
        for notification_id in notification_ids:
            try:
                self.github.mark_read(notification_id)
            except FETCH_ERRORS as err:
                logger.warning("marking %s read: %s", notification_id, err)

    def _github_failing(self, err: GitHubUnavailableError) -> None:
        now = self.clock()
        if self.failing_since is None:
            self.failing_since = now
            logger.warning("GitHub is unavailable, checking every %.0fs until it's back: %s", PROBE_EVERY, err)
        if not self.alerted and now - self.failing_since >= ALERT_AFTER:
            since = self.failing_since.strftime("%H:%M UTC")
            self.alerted = self._alert(f":warning: GitHub has been unavailable since {since}\n{escape(str(err))}")

    def _github_working(self) -> None:
        if self.failing_since is None:
            return
        logger.info("GitHub is back after %s, caught up", self.clock() - self.failing_since)
        if self.alerted:
            self._alert(":large_green_circle: GitHub is back, and everything from the outage has been caught up")
        self.failing_since, self.alerted = None, False

    def _alert(self, text: str) -> bool:
        try:
            self.slack.post(text)
        except SlackError as err:
            logger.warning("posting an alert: %s", err)
            return False
        return True

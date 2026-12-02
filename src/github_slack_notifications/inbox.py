import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from urllib.parse import quote

from pydantic import BaseModel, TypeAdapter

from github_slack_notifications.events import Event, EventKind, Link
from github_slack_notifications.github import GitHub, GitHubError, GitHubUnavailableError, Notification, web_url
lazy from github_slack_notifications.settings import Settings
lazy from github_slack_notifications.state import State

# Each poll reaches this far behind the last one, because GitHub can surface a notification a little late.
POLL_OVERLAP = timedelta(minutes=5)
FIRST_POLL_LOOKBACK = timedelta(minutes=15)
WORKFLOW_RUN_TITLE = re.compile(r"^(?P<workflow>.+?) workflow run (?P<outcome>\w+) for (?P<branch>.+) branch$")
FAILED_RUN_OUTCOMES = frozenset({"failed", "timed_out", "cancelled"})


class _Release(BaseModel):
    html_url: str
    tag_name: str


_RELEASE = TypeAdapter(_Release)


@dataclass
class InboxNews:
    threads: set[str] = field(default_factory=set)
    events: list[Event] = field(default_factory=list)
    to_mark_read: list[str] = field(default_factory=list)


def read_inbox(
    gh: GitHub, state: State, settings: Settings, own_branches: set[tuple[str, str]], now: datetime
) -> InboxNews:
    """Collect the threads GitHub notified you about, and events for notifications that aren't about a thread.

    own_branches holds (repo, branch) for your open pull requests, whose CI the thread sync already covers.
    """
    since = state.inbox_polled_at - POLL_OVERLAP if state.inbox_polled_at else now - FIRST_POLL_LOOKBACK
    poll = gh.poll(since, last_modified=state.inbox_last_modified, include_read=not settings.mute.already_read)
    news = InboxNews()
    if poll.unchanged:
        return news
    fresh = [
        n
        for n in poll.notifications
        if (handled := state.inbox_handled.get(n.id)) is None or n.updated_at > handled
        if n.reason not in settings.mute.reasons and not settings.is_muted_repo(n.repository.full_name)
    ]
    for n in fresh:
        if n.subject.type in {"PullRequest", "Issue"} and n.subject.url:
            news.threads.add(web_url(n.subject.url))
        elif (event := _event(gh, n, own_branches)) is not None:
            news.events.append(event)
        news.to_mark_read.append(n.id)
    state.inbox_polled_at, state.inbox_last_modified = poll.server_time, poll.last_modified
    state.inbox_handled = {n.id: n.updated_at for n in poll.notifications}
    return news


def _event(gh: GitHub, n: Notification, own_branches: set[tuple[str, str]]) -> Event | None:
    def event(kind: EventKind, url: str, subject: Link, detail: str = "") -> Event:
        return Event(
            id=f"inbox:{n.id}:{n.updated_at.isoformat()}",
            kind=kind,
            at=n.updated_at,
            url=url,
            repo=Link(url=n.repository.html_url, text=n.repository.full_name),
            subject=subject,
            detail=detail,
        )

    match n.subject.type:
        case "CheckSuite":
            run = WORKFLOW_RUN_TITLE.match(n.subject.title)
            if run is None or run["outcome"] not in FAILED_RUN_OUTCOMES:
                return None
            if (n.repository.full_name, run["branch"]) in own_branches:
                return None
            runs = f"{n.repository.html_url}/actions?query={quote(f'branch:{run["branch"]}')}"
            return event(
                EventKind.CI_FAILED, runs, Link(url=runs, text=f"{run['workflow']} on {run['branch']}"), run["workflow"]
            )
        case "Release" if n.subject.url:
            try:
                release = gh.get(n.subject.url, _RELEASE)
            except GitHubUnavailableError:
                raise
            except GitHubError:
                release = _Release(html_url=f"{n.repository.html_url}/releases", tag_name=n.subject.title)
            return event(EventKind.RELEASE, release.html_url, Link(url=release.html_url, text=release.tag_name))
    url = web_url(n.subject.url) if n.subject.url else n.repository.html_url
    words = re.sub(r"(?<=.)([A-Z])", lambda m: f" {m[1].lower()}", n.subject.type)
    return event(EventKind.OTHER, url, Link(url=url, text=n.subject.title), words)

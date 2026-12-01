import logging
import re
lazy from collections.abc import Callable, Collection

from pydantic import BaseModel, TypeAdapter

from github_slack_notifications.activity import describe_thread
from github_slack_notifications.checks import describe_checks
from github_slack_notifications.events import Description, Event, EventKind, Link
from github_slack_notifications.github import FETCH_ERRORS, GitHub, GitHubError, Notification, web_url

logger = logging.getLogger(__name__)


class _Release(BaseModel):
    html_url: str
    tag_name: str


_RELEASE = TypeAdapter(_Release)


def describe(
    gh: GitHub,
    n: Notification,
    *,
    is_muted: Callable[[EventKind], bool],
    ignored_checks: Collection[str],
) -> Description:
    """Describe a notification by looking up the pull request, issue, workflow run or release behind it.

    When that lookup fails the notification still goes out, with just its title.
    """
    try:
        match n.subject.type:
            case "PullRequest" | "Issue":
                return describe_thread(gh, n, is_muted=is_muted)
            case "CheckSuite":
                return describe_checks(gh, n, ignored=ignored_checks)
            case "Release":
                return Description(describe_release(gh, n))
    except FETCH_ERRORS as err:
        logger.warning("notification %s: %s; posting its title only", n.id, err)
    return Description(title_only(n))


def describe_release(gh: GitHub, n: Notification) -> Event:
    if n.subject.url is None:
        msg = f"notification {n.id} has no subject URL"
        raise GitHubError(msg)
    release = gh.get(n.subject.url, _RELEASE)
    return Event(
        kind=EventKind.RELEASE,
        url=release.html_url,
        repo=Link(url=n.repository.html_url, text=n.repository.full_name),
        subject=Link(url=release.html_url, text=release.tag_name),
    )


def title_only(n: Notification) -> Event:
    url = web_url(n.subject.url) if n.subject.url else n.repository.html_url
    return Event(
        kind=EventKind.OTHER,
        detail=as_words(n.subject.type),
        url=url,
        repo=Link(url=n.repository.html_url, text=n.repository.full_name),
        subject=Link(url=url, text=n.subject.title),
    )


def as_words(type_name: str) -> str:
    """Spell a subject type like RepositoryVulnerabilityAlert as "Repository vulnerability alert"."""
    return re.sub(r"(?<=.)([A-Z])", lambda m: f" {m[1].lower()}", type_name)

from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from pydantic import TypeAdapter

from github_slack_notifications.discover import WAITING_ON_YOU
from github_slack_notifications.events import Event, EventKind, Link
from github_slack_notifications.threads import ACTOR, Parent, Searched, name_of, search_all
lazy from github_slack_notifications.github import GitHub
lazy from github_slack_notifications.settings import Digest

QUERY = f"""
query WaitingOnYou($query: String!, $after: String) {{
  search(type: ISSUE, query: $query, first: 100, after: $after) {{
    pageInfo {{ hasNextPage endCursor }}
    nodes {{
      ... on PullRequest {{ url number title createdAt author {{ ...Actor }} repository {{ nameWithOwner url }} }}
    }}
  }}
}}
{ACTOR}
"""
WAITING_URL = "https://github.com/pulls/review-requested"
SATURDAY = 5


class _Waiting(Parent):
    created_at: datetime


_SEARCH = TypeAdapter(Searched[_Waiting])


def local_date(now: datetime, settings: Digest) -> date:
    """Give the day it is where the digest goes out, which counts as the day it was sent."""
    return now.astimezone(ZoneInfo(settings.timezone)).date()


def due(now: datetime, settings: Digest, last_sent: date | None) -> bool:
    """Whether the digest should go out now: past its time today, on a day it runs, and not sent yet today."""
    local = now.astimezone(ZoneInfo(settings.timezone))
    if settings.weekdays_only and local.weekday() >= SATURDAY:
        return False
    hour, minute = (int(part) for part in settings.time.split(":"))
    return local.time() >= time(hour, minute) and last_sent != local_date(now, settings)


def review_digest(gh: GitHub, now: datetime) -> Event | None:
    """List the pull requests waiting on your review, oldest first, or None when there are none."""
    waiting = search_all(gh, QUERY, {"query": WAITING_ON_YOU}, _SEARCH)
    if not waiting:
        return None
    waiting.sort(key=lambda pr: pr.created_at)
    details = [
        Link(
            url=pr.url,
            text=f"{pr.repository.name_with_owner}#{pr.number} {pr.title}, from {name_of(pr.author)}, "
            f"open {(now - pr.created_at).days} days",
        )
        for pr in waiting
    ]
    noun = "pull request" if len(waiting) == 1 else "pull requests"
    return Event(
        id=f"review-digest:{now.date().isoformat()}",
        kind=EventKind.REVIEW_DIGEST,
        at=now,
        detail=f"{len(waiting)} {noun}",
        url=WAITING_URL,
        # It covers the pull requests listed under it, so it has no title of its own.
        repo=Link(url="", text=""),
        subject=Link(url=WAITING_URL, text=""),
        details=details,
    )

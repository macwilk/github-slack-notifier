import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
lazy from collections.abc import Callable

from pydantic import BaseModel, TypeAdapter

from github_slack_notifications.changes import fetch_changes
from github_slack_notifications.events import Description, Event, EventKind, Link, PullRef
from github_slack_notifications.github import FETCH_ERRORS, GitHub, GitHubError, Notification, User
from github_slack_notifications.happening import Happening

logger = logging.getLogger(__name__)

# GitHub stamps a notification a little before everything it reports has landed, so activity up to this long
# either side of the stamp counts as its cause when the thread hasn't been read since.
STAMP_DRIFT = timedelta(minutes=3)
# Activity this close together is one action, like a review submitted together with a comment.
ONE_ACTION = timedelta(minutes=1)

VERDICTS = frozenset({EventKind.APPROVED, EventKind.CHANGES_REQUESTED})
# Reasons that stay attached to a thread and come back with every later update to it.
STICKY_REASONS = {
    "review_requested": EventKind.REVIEW_REQUESTED,
    "assign": EventKind.ASSIGNED,
    "mention": EventKind.MENTIONED,
    "team_mention": EventKind.MENTIONED,
}


def never_muted(_: EventKind) -> bool:
    return False


@dataclass
class ThreadFacts:
    created_at: datetime
    viewer: str = ""
    finished: Happening | None = None
    review: Happening | None = None
    comment: Happening | None = None
    is_muted: Callable[[EventKind], bool] = never_muted
    changes: Callable[[], list[Happening]] = list

    def worth_showing(self, h: Happening) -> bool:
        by_viewer = bool(self.viewer) and h.actor.lower() == self.viewer.lower()
        return not by_viewer and not self.is_muted(h.kind)

    def unless_muted(self, h: Happening) -> Happening | None:
        return None if self.is_muted(h.kind) else h

    def direct_activity(self) -> list[Happening]:
        """Return the merge or close, review and comment, ordered by which to show when several land at once."""
        verdict = self.review if self.review and self.review.kind in VERDICTS else None
        other_review = self.review if self.review and self.review.kind not in VERDICTS else None
        return [h for h in (self.finished, verdict, self.comment, other_review) if h is not None]


def window_start(n: Notification) -> datetime:
    """When the stretch of activity this notification reports began.

    That's when you last read the thread, or shortly before the update if you haven't read it since.
    """
    if n.last_read_at is not None and n.last_read_at < n.updated_at:
        return n.last_read_at
    return n.updated_at - STAMP_DRIFT


def in_window(n: Notification, at: datetime) -> bool:
    return window_start(n) < at <= n.updated_at + STAMP_DRIFT


@dataclass(frozen=True)
class _Search:
    found: bool
    shown: Happening | None = None


def _search(n: Notification, candidates: list[Happening], facts: ThreadFacts) -> _Search:
    """Find the latest action in the window and what of it, if anything, is worth showing."""
    recent = [h for h in candidates if in_window(n, h.at)]
    if not recent:
        return _Search(found=False)
    latest = max(h.at for h in recent)
    action = [h for h in recent if h.at >= latest - ONE_ACTION]
    return _Search(found=True, shown=next((h for h in action if facts.worth_showing(h)), None))


def explain(n: Notification, facts: ThreadFacts) -> Happening | None:
    """Return what to tell you about this update to a thread, or None when it isn't worth a message."""
    if (direct := _search(n, facts.direct_activity(), facts)).found:
        return direct.shown
    if sticky := STICKY_REASONS.get(n.reason):
        changed = _search(n, facts.changes(), facts)
        if changed.found and changed.shown is None:
            return None
        return facts.unless_muted(Happening(sticky, n.updated_at))
    if facts.finished is not None:
        # Something after the merge or close you were already told about, like the branch being deleted.
        return None
    return _explain_other_update(n, facts)


def _explain_other_update(n: Notification, facts: ThreadFacts) -> Happening | None:
    if in_window(n, facts.created_at):
        return facts.unless_muted(Happening(EventKind.OPENED, facts.created_at))
    if (changed := _search(n, facts.changes(), facts)).found:
        return changed.shown
    return facts.unless_muted(Happening(EventKind.UPDATED, n.updated_at))


class _Thread(BaseModel):
    number: int
    html_url: str
    state: str
    user: User
    created_at: datetime
    closed_at: datetime | None = None
    merged_at: datetime | None = None
    merged_by: User | None = None


class _Comment(BaseModel):
    user: User
    html_url: str
    created_at: datetime
    in_reply_to_id: int | None = None


class _Review(BaseModel):
    id: int
    user: User
    html_url: str
    state: str
    submitted_at: datetime | None = None
    body: str | None = None


class _ReviewComment(BaseModel):
    html_url: str
    in_reply_to_id: int | None = None


_THREAD = TypeAdapter(_Thread)
_COMMENT = TypeAdapter(_Comment)
_REVIEW = TypeAdapter(_Review)
_REVIEWS = TypeAdapter(list[_Review])
_REVIEW_COMMENTS = TypeAdapter(list[_ReviewComment])


def describe_thread(gh: GitHub, n: Notification, *, is_muted: Callable[[EventKind], bool]) -> Description:
    if n.subject.url is None:
        msg = f"notification {n.id} has no subject URL"
        raise GitHubError(msg)
    thread = gh.get(n.subject.url, _THREAD)
    is_pull = n.subject.type == "PullRequest"
    comment, review = _attempt(n, "latest comment", lambda: latest_comment(gh, n)) or (None, None)
    if is_pull and review is None:
        review = _attempt(n, "reviews", lambda: newest_review(gh, n.subject.url or ""))
    facts = ThreadFacts(
        created_at=thread.created_at,
        viewer=_attempt(n, "viewer", lambda: gh.login) or "",
        finished=_finished(thread),
        review=review,
        comment=comment,
        is_muted=is_muted,
        changes=lambda: _attempt(n, "changes", lambda: fetch_changes(gh, n, thread.number, window_start(n))) or [],
    )
    own_pull = None
    if is_pull and thread.state == "open" and facts.viewer and thread.user.login.lower() == facts.viewer.lower():
        own_pull = PullRef(n.repository.full_name, thread.number)

    happening = explain(n, facts)
    if happening is None:
        return Description(None, own_pull)
    event = Event(
        kind=happening.kind,
        actor=happening.actor,
        detail=happening.detail,
        url=happening.url or thread.html_url,
        repo=Link(url=n.repository.html_url, text=n.repository.full_name),
        subject=Link(url=thread.html_url, text=f"#{thread.number} {n.subject.title}"),
    )
    return Description(event, own_pull)


def _finished(thread: _Thread) -> Happening | None:
    if thread.merged_at is not None:
        return Happening(EventKind.MERGED, thread.merged_at, thread.merged_by.login if thread.merged_by else "")
    if thread.closed_at is not None:
        return Happening(EventKind.CLOSED, thread.closed_at)
    return None


def _attempt[T](n: Notification, what: str, fetch: Callable[[], T]) -> T | None:
    """Fetch one supporting fact, logging a failure so the notification still goes out without it."""
    try:
        return fetch()
    except FETCH_ERRORS as err:
        logger.warning("notification %s: %s: %s", n.id, what, err)
        return None


def latest_comment(gh: GitHub, n: Notification) -> tuple[Happening | None, Happening | None]:
    """Return the thread's latest comment and latest review, of which GitHub names at most one."""
    url = n.subject.latest_comment_url
    if not url or url == n.subject.url:
        return None, None
    if "/reviews/" in url:
        return None, review_happening(gh, gh.get(url, _REVIEW), url)
    comment = gh.get(url, _COMMENT)
    if comment.in_reply_to_id:
        kind = EventKind.REVIEW_REPLY
    elif "/pulls/comments/" in url:
        kind = EventKind.REVIEW_COMMENT
    else:
        kind = EventKind.COMMENT
    return Happening(kind, comment.created_at, comment.user.login, comment.html_url), None


def newest_review(gh: GitHub, pull_url: str) -> Happening | None:
    first = gh.request("GET", f"{pull_url}/reviews?per_page=100")
    if last_page := first.links.get("last", {}).get("url"):
        reviews = gh.get(last_page, _REVIEWS)
    else:
        reviews = _REVIEWS.validate_json(first.content)
    submitted = [r for r in reviews if r.submitted_at is not None]
    if not submitted:
        return None
    return review_happening(gh, submitted[-1], f"{pull_url}/reviews/{submitted[-1].id}")


def review_happening(gh: GitHub, review: _Review, review_url: str) -> Happening | None:
    if review.submitted_at is None:
        return None
    kind = {"APPROVED": EventKind.APPROVED, "CHANGES_REQUESTED": EventKind.CHANGES_REQUESTED}.get(
        review.state, EventKind.REVIEW_COMMENT
    )
    happening = Happening(kind, review.submitted_at, review.user.login, review.html_url)
    if review.state == "COMMENTED" and not review.body:
        comments = gh.get(f"{review_url}/comments", _REVIEW_COMMENTS)
        # Replying in a review thread files a review holding nothing but that reply.
        if comments and all(c.in_reply_to_id for c in comments):
            return replace(happening, kind=EventKind.REVIEW_REPLY, url=comments[0].html_url)
    return happening

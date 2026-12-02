import logging
import re
from dataclasses import dataclass
from functools import cached_property
from typing import Any
lazy from collections.abc import Callable, Iterable
lazy from datetime import datetime

from pydantic import TypeAdapter

from github_slack_notifications.ci import summarize
from github_slack_notifications.events import Event, EventKind, Link
from github_slack_notifications.github import FETCH_ERRORS, GitHubUnavailableError
from github_slack_notifications.threads import (
    Asks,
    Assigned,
    Comment,
    Happened,
    Item,
    Merging,
    Node,
    PullRequest,
    PushedCommit,
    Renamed,
    Review,
    ReviewDismissed,
    Reviewer,
    ReviewRequested,
    Thread,
    name_of,
)
lazy from github_slack_notifications.github import GitHub
lazy from github_slack_notifications.state import ThreadState

logger = logging.getLogger(__name__)

EXCERPT_LENGTH = 1500
# For a reminder of what was reacted to or resolved, rather than the thing itself.
QUOTE_LENGTH = 280
# UNSTABLE means checks that aren't required are failing, like preview deploys, which don't hold up a merge.
MERGEABLE_STATES = frozenset({"CLEAN", "HAS_HOOKS", "UNSTABLE"})
HAPPENED_KINDS = {
    "MergedEvent": EventKind.MERGED,
    "ClosedEvent": EventKind.CLOSED,
    "ReopenedEvent": EventKind.REOPENED,
    "ReadyForReviewEvent": EventKind.READY_FOR_REVIEW,
    "ConvertToDraftEvent": EventKind.CONVERTED_TO_DRAFT,
    "BaseRefChangedEvent": EventKind.BASE_CHANGED,
    "HeadRefForcePushedEvent": EventKind.FORCE_PUSHED,
}
MERGING_KINDS = {
    "AddedToMergeQueueEvent": EventKind.ADDED_TO_MERGE_QUEUE,
    "RemovedFromMergeQueueEvent": EventKind.REMOVED_FROM_MERGE_QUEUE,
    "AutoMergeEnabledEvent": EventKind.AUTO_MERGE_ENABLED,
    "AutoMergeDisabledEvent": EventKind.AUTO_MERGE_DISABLED,
}
# The timeline items each kind is worked out from. Issues have only some of them.
ITEMS: dict[EventKind, tuple[str, ...]] = {
    EventKind.COMMENT: ("ISSUE_COMMENT",),
    EventKind.MENTIONED: ("ISSUE_COMMENT", "PULL_REQUEST_REVIEW"),
    EventKind.APPROVED: ("PULL_REQUEST_REVIEW",),
    EventKind.CHANGES_REQUESTED: ("PULL_REQUEST_REVIEW",),
    EventKind.REVIEW_COMMENT: ("PULL_REQUEST_REVIEW",),
    EventKind.REVIEW_REPLY: ("PULL_REQUEST_REVIEW",),
    EventKind.REVIEW_DISMISSED: ("REVIEW_DISMISSED_EVENT",),
    EventKind.REVIEW_REQUESTED: ("REVIEW_REQUESTED_EVENT",),
    EventKind.REVIEW_REQUEST_REMOVED: ("REVIEW_REQUEST_REMOVED_EVENT",),
    EventKind.ASSIGNED: ("ASSIGNED_EVENT",),
    EventKind.UNASSIGNED: ("UNASSIGNED_EVENT",),
    EventKind.MERGED: ("MERGED_EVENT",),
    EventKind.CLOSED: ("CLOSED_EVENT",),
    EventKind.REOPENED: ("REOPENED_EVENT",),
    EventKind.READY_FOR_REVIEW: ("READY_FOR_REVIEW_EVENT",),
    EventKind.CONVERTED_TO_DRAFT: ("CONVERT_TO_DRAFT_EVENT",),
    EventKind.RENAMED: ("RENAMED_TITLE_EVENT",),
    EventKind.BASE_CHANGED: ("BASE_REF_CHANGED_EVENT",),
    EventKind.FORCE_PUSHED: ("HEAD_REF_FORCE_PUSHED_EVENT",),
    EventKind.ADDED_TO_MERGE_QUEUE: ("ADDED_TO_MERGE_QUEUE_EVENT",),
    EventKind.REMOVED_FROM_MERGE_QUEUE: ("REMOVED_FROM_MERGE_QUEUE_EVENT",),
    EventKind.AUTO_MERGE_ENABLED: ("AUTO_MERGE_ENABLED_EVENT",),
    EventKind.AUTO_MERGE_DISABLED: ("AUTO_MERGE_DISABLED_EVENT",),
}
ISSUE_ITEMS = frozenset(
    {"ISSUE_COMMENT", "ASSIGNED_EVENT", "UNASSIGNED_EVENT", "CLOSED_EVENT", "REOPENED_EVENT", "RENAMED_TITLE_EVENT"}
)
CI_KINDS = frozenset({EventKind.CI_FAILED, EventKind.CI_RUNNING, EventKind.CI_PASSED})
# Others changing these about a thread only matters when it's yours.
AUTHOR_ONLY_KINDS = frozenset({EventKind.CONVERTED_TO_DRAFT, EventKind.BASE_CHANGED, EventKind.FORCE_PUSHED})
_MENTION = re.compile(r"(?<![\w@/.-])@([A-Za-z0-9][A-Za-z0-9-]*(?:/[A-Za-z0-9_.-]+)?)")


@dataclass(frozen=True)
class Viewer:
    login: str
    # Teams as org/slug, lowercase, for review requests and mentions aimed at a team.
    teams: frozenset[str] = frozenset()

    def is_me(self, name: str) -> bool:
        return name.lower() == self.login.lower()

    def is_requested(self, reviewer: Reviewer | None) -> bool:
        if reviewer is None:
            return False
        return self.is_me(reviewer.login) or reviewer.combined_slug.lower() in self.teams

    def mentioned_in(self, text: str) -> bool:
        return any(handle.lower() in self._handles for handle in _MENTION.findall(text))

    @cached_property
    def _handles(self) -> frozenset[str]:
        return frozenset({self.login.lower(), *self.teams})


def asks_for(wanted: Iterable[EventKind]) -> Asks:
    """Work out what to fetch about threads for the kinds wanted, and nothing more."""
    wanted = set(wanted)
    items = sorted({item for kind in wanted for item in ITEMS.get(kind, ())})
    return Asks(
        pull_items=tuple(items),
        issue_items=tuple(item for item in items if item in ISSUE_ITEMS),
        ci=bool(wanted & CI_KINDS),
        commits=EventKind.COMMITTED in wanted,
    )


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


def fetch_viewer(gh: GitHub) -> Viewer:
    """Find out who you are, and the teams you're on, for review requests and mentions aimed at a team."""
    login = gh.login
    try:
        orgs = gh.graphql(TEAMS_QUERY, {"login": login}, _TEAMS).viewer.organizations.nodes
        teams = frozenset(team.combined_slug.lower() for org in orgs for team in org.teams.nodes)
    except GitHubUnavailableError:
        raise
    except FETCH_ERRORS as err:
        logger.warning("couldn't read your teams, so team mentions and requests won't count: %s", err)
        teams = frozenset()
    return Viewer(login=login, teams=teams)


@dataclass(frozen=True)
class Rules:
    is_muted_author: Callable[[str], bool]
    ignored_checks: Callable[[str], frozenset[str]]
    app_reactions_muted: bool = True


def excerpt(text: str, limit: int = EXCERPT_LENGTH) -> str:
    """Clean a comment up for Slack, keeping its paragraphs and links, and Greptile's badges as their labels.

    Image buttons, like Greptile's "fix in your editor" ones, are dropped.
    """
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    text = re.sub(r'<a\b[^>]*\bhref=""[^>]*>\s*<img[^>]*\balt="([^"]*)"[^>]*>\s*</a>', r"\1", text)
    text = re.sub(r'<a\b[^>]*\bhref="(https?://[^"]+)"[^>]*>([^<]+)</a>', r"[\2](\1)", text)
    text = re.sub(r"<a\b[^>]*>.*?</a>", "", text, flags=re.DOTALL)
    text = re.sub(r"<img[^>]*\balt=\"([^\"]*)\"[^>]*>", r"\1", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = "\n".join(line.rstrip() for line in text.splitlines())
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0] + "…"


def people(names: list[str]) -> str:
    """Name everyone once, in order, as "kim, lee and sam"."""
    unique = list(dict.fromkeys(names))
    return " and ".join([", ".join(unique[:-1]), unique[-1]]) if len(unique) > 1 else "".join(unique)


def by_someone_else(actor: str, viewer: Viewer, rules: Rules) -> bool:
    """Whether what someone did is worth telling: not yours, and not from someone muted."""
    return not viewer.is_me(actor) and not rules.is_muted_author(actor)


@dataclass(frozen=True)
class _Context:
    thread: Thread
    viewer: Viewer
    rules: Rules
    mine: bool
    following: bool

    def by_someone_else(self, actor: str) -> bool:
        return by_someone_else(actor, self.viewer, self.rules)

    def event(self, kind: EventKind, *, event_id: str, at: datetime, url: str, **fields: object) -> Event:
        return Event.model_validate(
            {"id": event_id, "kind": kind, "at": at, "url": url, **self.thread.about(), **fields}
        )


def _comment(c: _Context, item: Comment) -> Event | None:
    actor = name_of(item.author)
    if not c.by_someone_else(actor):
        return None
    if not c.mine and c.viewer.mentioned_in(item.body):
        kind = EventKind.MENTIONED
    elif c.following:
        kind = EventKind.COMMENT
    else:
        return None
    return c.event(kind, event_id=item.id, at=item.created_at, url=item.url, actor=actor, excerpt=excerpt(item.body))


def _review(c: _Context, item: Review) -> Event | None:
    actor = name_of(item.author)
    if item.submitted_at is None or not c.by_someone_else(actor):
        return None
    comments = item.comments.nodes
    only_replies = not item.body.strip() and bool(comments) and all(comment.reply_to for comment in comments)
    replies_to_me = any(
        comment.reply_to and comment.reply_to.author and c.viewer.is_me(comment.reply_to.author.name)
        for comment in comments
    )
    text = next((t for t in (item.body, *(comment.body for comment in comments)) if t.strip()), "")
    kind = {"APPROVED": EventKind.APPROVED, "CHANGES_REQUESTED": EventKind.CHANGES_REQUESTED}.get(
        item.state, EventKind.REVIEW_REPLY if only_replies else EventKind.REVIEW_COMMENT
    )
    if not (c.mine or c.following or replies_to_me):
        if not c.viewer.mentioned_in(" ".join(t for t in (item.body, *(cm.body for cm in comments)))):
            return None
        kind = EventKind.MENTIONED
    # A review with no summary of its own is its comments, so link and place it at the first one.
    url = comments[0].url if comments and not item.body.strip() else item.url
    located = next((comment.location for comment in comments if comment.location), "")
    others = len(comments) - 1
    more = f"and {others} more comment{'s' if others > 1 else ''}" if others > 0 else ""
    return c.event(
        kind,
        event_id=item.id,
        at=item.submitted_at,
        url=url,
        actor=actor,
        excerpt=excerpt(text),
        location=located,
        detail=more,
    )


def _review_requested(c: _Context, item: ReviewRequested) -> Event | None:
    reviewer = item.requested_reviewer
    if not c.viewer.is_requested(reviewer):
        return None
    team = reviewer.combined_slug if reviewer and reviewer.typename == "Team" else ""
    actor = name_of(item.actor)
    kind = EventKind.REVIEW_REQUESTED if item.typename == "ReviewRequestedEvent" else EventKind.REVIEW_REQUEST_REMOVED
    # detail says whom it's for, which is how a withdrawal finds the request it takes back.
    target = f"a review from {team}" if team else "your review"
    return c.event(
        kind, event_id=item.id, at=item.created_at, url=c.thread.url, actor=actor, detail=team, target=target
    )


def _assigned(c: _Context, item: Assigned) -> Event | None:
    actor = name_of(item.actor)
    if item.assignee is None or not c.viewer.is_me(item.assignee.login):
        return None
    if item.typename == "UnassignedEvent":
        # Struck out whoever did it, since the post saying you're assigned is out of date either way.
        return c.event(EventKind.UNASSIGNED, event_id=item.id, at=item.created_at, url=c.thread.url, actor=actor)
    if not c.by_someone_else(actor):
        return None
    return c.event(EventKind.ASSIGNED, event_id=item.id, at=item.created_at, url=c.thread.url, actor=actor)


def _renamed(c: _Context, item: Renamed) -> Event | None:
    actor = name_of(item.actor)
    if not c.mine or not c.by_someone_else(actor):
        return None
    return c.event(
        EventKind.RENAMED,
        event_id=item.id,
        at=item.created_at,
        url=c.thread.url,
        actor=actor,
        detail=item.current_title,
    )


def _dismissed(c: _Context, item: ReviewDismissed) -> Event | None:
    actor = name_of(item.actor)
    reviewer = item.review.author if item.review else None
    your_review = reviewer is not None and c.viewer.is_me(reviewer.name)
    if not (c.mine or your_review) or not c.by_someone_else(actor):
        return None
    return c.event(EventKind.REVIEW_DISMISSED, event_id=item.id, at=item.created_at, url=c.thread.url, actor=actor)


def _happened(c: _Context, item: Happened) -> Event | None:
    actor = name_of(item.actor)
    kind = HAPPENED_KINDS[item.typename]
    if not (c.mine if kind in AUTHOR_ONLY_KINDS else c.following) or not c.by_someone_else(actor):
        return None
    return c.event(kind, event_id=item.id, at=item.created_at, url=c.thread.url, actor=actor)


def _merging(c: _Context, item: Merging) -> Event | None:
    actor = item.actor.name if item.actor else ""
    # Your own changes go unposted unless GitHub says why, as when it pulls your pull request from the queue.
    if not c.mine or (actor and not c.by_someone_else(actor) and not item.reason):
        return None
    return c.event(
        MERGING_KINDS[item.typename],
        event_id=item.id,
        at=item.created_at,
        url=c.thread.url,
        actor=actor,
        excerpt=excerpt(item.reason or ""),
    )


# The handler that works out each kind of timeline item's event.
_HANDLERS: dict[type, Callable[[_Context, Any], Event | None]] = {
    Comment: _comment,
    Review: _review,
    ReviewRequested: _review_requested,
    Assigned: _assigned,
    Renamed: _renamed,
    ReviewDismissed: _dismissed,
    Happened: _happened,
    Merging: _merging,
}


def _item(c: _Context, item: Item) -> Event | None:
    return _HANDLERS[type(item)](c, item)


def _approved(pr: PullRequest) -> bool:
    if pr.review_decision is not None:
        return pr.review_decision == "APPROVED"
    verdicts = {review.state for review in pr.latest_opinionated_reviews.nodes}
    return "APPROVED" in verdicts and "CHANGES_REQUESTED" not in verdicts


def _committed(c: _Context, pr: PullRequest, before: str, now: datetime) -> Event | None:
    """Gather the commits someone else pushed to your pull request since the head last seen, if there are any."""
    commits = [node.commit for node in pr.recent_commits.nodes]
    oids = [commit.oid for commit in commits]
    # Without the old head the branch was force-pushed, which has its own event, or moved too far to list.
    if before not in oids:
        return None
    theirs = [commit for commit in commits[oids.index(before) + 1 :] if c.by_someone_else(_author(commit))]
    if not theirs:
        return None
    noun = "commit" if len(theirs) == 1 else "commits"
    return c.event(
        EventKind.COMMITTED,
        event_id=f"committed:{pr.url}:{pr.head_ref_oid}",
        at=now,
        url=f"{pr.url}/commits",
        actor=people([_author(commit) for commit in theirs]),
        detail=f"{len(theirs)} {noun}",
        details=[Link(url=commit.url, text=commit.message_headline, note=commit.abbreviated_oid) for commit in theirs],
    )


def _author(commit: PushedCommit) -> str:
    return commit.author.login if commit.author else "ghost"


def _pull_state_events(c: _Context, pr: PullRequest, previous: ThreadState, now: datetime) -> list[Event]:
    """Work out the events that come from how a pull request stands rather than from its timeline."""
    events: list[Event] = []
    head = pr.head_ref_oid
    if c.mine and pr.state == "OPEN":
        result = summarize(pr.rollup, c.rules.ignored_checks(pr.repository.name_with_owner))
        if result is not None and result.kind != previous.ci:
            events.append(
                c.event(
                    result.kind,
                    event_id=f"ci:{pr.url}:{head}:{previous.ci}:{result.kind}",
                    at=now,
                    url=f"{pr.url}/checks",
                    detail=result.detail,
                    details=result.failed,
                    commit=head[:7],
                )
            )
        if pr.mergeable == "CONFLICTING" and previous.conflict_at_head != head:
            events.append(c.event(EventKind.MERGE_CONFLICT, event_id=f"conflict:{pr.url}:{head}", at=now, url=pr.url))
        ready = not pr.is_draft and pr.merge_state_status in MERGEABLE_STATES and _approved(pr)
        if ready and previous.ready_at_head != head:
            events.append(c.event(EventKind.READY_TO_MERGE, event_id=f"ready:{pr.url}:{head}", at=now, url=pr.url))
        if previous.head and head != previous.head and (committed := _committed(c, pr, previous.head, now)):
            events.append(committed)
    reviewed = pr.viewer_reviews.total_count > 0
    if not c.mine and reviewed and previous.head and head != previous.head and pr.state == "OPEN":
        events.append(c.event(EventKind.PUSHED, event_id=f"pushed:{pr.url}:{head}", at=now, url=f"{pr.url}/files"))
    return events


def updates(
    thread: Thread, previous: ThreadState, viewer: Viewer, rules: Rules, now: datetime
) -> tuple[list[Event], ThreadState]:
    """Return what's new on a thread worth telling the viewer, and the thread's state once it's been told.

    previous holds what was last seen. For a thread seen for the first time it starts from the moment the
    thread counts as new from, with nothing posted.
    """
    pr = thread if isinstance(thread, PullRequest) else None
    mine = viewer.is_me(name_of(thread.author))
    requested = pr is not None and any(viewer.is_requested(r.requested_reviewer) for r in pr.review_requests.nodes)
    reviewed = pr is not None and pr.viewer_reviews.total_count > 0
    assigned = viewer.login.lower() in thread.assignees.names
    following = mine or assigned or requested or reviewed or thread.viewer_subscription == "SUBSCRIBED"
    c = _Context(thread=thread, viewer=viewer, rules=rules, mine=mine, following=following)

    items = sorted(thread.timeline_items.nodes if thread.timeline_items else [], key=lambda i: i.created_at)
    events = [e for item in items if (e := _item(c, item)) is not None]

    edited_since = previous.description_edited_at or previous.cursor
    if mine and thread.last_edited_at and thread.last_edited_at > edited_since:
        editor = name_of(thread.editor)
        if c.by_someone_else(editor):
            events.append(
                c.event(
                    EventKind.EDITED,
                    event_id=f"edited:{thread.url}:{thread.last_edited_at.isoformat()}",
                    at=thread.last_edited_at,
                    url=thread.url,
                    actor=editor,
                )
            )
    if pr is not None:
        events += _pull_state_events(c, pr, previous, now)

    state = previous.model_copy(
        update={
            # A timeline not asked for counts as read up to now, so wanting more later doesn't dig up the past.
            "cursor": max([previous.cursor, *(item.created_at for item in items)])
            if thread.timeline_items is not None
            else max(previous.cursor, now),
            "synced_at": now,
            "open": thread.state == "OPEN",
            "mine": mine,
            "reviewing": requested or reviewed,
            "description_edited_at": thread.last_edited_at or previous.description_edited_at,
        }
    )
    if pr is not None:
        state.head, state.head_ref = pr.head_ref_oid, pr.head_ref_name
        for e in events:
            match e.kind:
                # Running isn't a result: CI that passes again after running isn't news.
                case EventKind.CI_FAILED | EventKind.CI_PASSED:
                    state.ci = e.kind
                case EventKind.MERGE_CONFLICT:
                    state.conflict_at_head = pr.head_ref_oid
                case EventKind.READY_TO_MERGE:
                    state.ready_at_head = pr.head_ref_oid
    return events, state

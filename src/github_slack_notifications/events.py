from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field


class EventKind(StrEnum):
    COMMENT = "comment"
    APPROVED = "approved"
    CHANGES_REQUESTED = "changes_requested"
    REVIEW_COMMENT = "review_comment"
    REVIEW_REPLY = "review_reply"
    REVIEW_DISMISSED = "review_dismissed"
    RESOLVED = "resolved"
    UNRESOLVED = "unresolved"
    REACTED = "reacted"
    REVIEW_REQUESTED = "review_requested"
    ASSIGNED = "assigned"
    MENTIONED = "mentioned"
    MERGED = "merged"
    CLOSED = "closed"
    REOPENED = "reopened"
    READY_FOR_REVIEW = "ready_for_review"
    CONVERTED_TO_DRAFT = "converted_to_draft"
    RENAMED = "renamed"
    BASE_CHANGED = "base_changed"
    FORCE_PUSHED = "force_pushed"
    PUSHED = "pushed"
    COMMITTED = "committed"
    EDITED = "edited"
    CI_FAILED = "ci_failed"
    CI_RUNNING = "ci_running"
    CI_PASSED = "ci_passed"
    MERGE_CONFLICT = "merge_conflict"
    READY_TO_MERGE = "ready_to_merge"
    ADDED_TO_MERGE_QUEUE = "added_to_merge_queue"
    REMOVED_FROM_MERGE_QUEUE = "removed_from_merge_queue"
    AUTO_MERGE_ENABLED = "auto_merge_enabled"
    AUTO_MERGE_DISABLED = "auto_merge_disabled"
    REVIEW_REQUEST_REMOVED = "review_request_removed"
    UNASSIGNED = "unassigned"
    RELEASE = "release"
    REVIEW_DIGEST = "review_digest"
    OTHER = "other"


# Kinds that need the pull requests and issues that concern you read, which is everything but what the notification
# inbox and the daily digest give on their own. Reactions and resolves are looked for on the pull requests found.
NEEDS_THREADS = frozenset(EventKind) - {EventKind.RELEASE, EventKind.OTHER, EventKind.REVIEW_DIGEST}

# Kinds that take back an earlier kind of event: its post gets struck out instead of a new one going up.
WITHDRAWS = {EventKind.REVIEW_REQUEST_REMOVED: EventKind.REVIEW_REQUESTED, EventKind.UNASSIGNED: EventKind.ASSIGNED}


class Link(BaseModel):
    url: str
    text: str
    # A quieter aside after the link, like the workflow a failing check belongs to.
    note: str = ""


class Event(BaseModel):
    # The same id is never posted twice, whichever way GitHub surfaced it.
    id: str
    kind: EventKind
    at: datetime
    actor: str = ""
    detail: str = ""
    excerpt: str = ""
    # What it was done to, like "your comment", and where on a pull request: a file and line, the branches, the
    # head commit.
    target: str = ""
    location: str = ""
    branch: str = ""
    commit: str = ""
    url: str
    repo: Link
    subject: Link
    details: list[Link] = Field(default_factory=list)
    # The pull request or issue whose Slack thread the event belongs in, if any.
    thread: str = ""

from dataclasses import dataclass
from enum import StrEnum
from typing import NamedTuple

from pydantic import BaseModel, Field


class EventKind(StrEnum):
    MERGED = "merged"
    CLOSED = "closed"
    REOPENED = "reopened"
    OPENED = "opened"
    UPDATED = "updated"
    APPROVED = "approved"
    CHANGES_REQUESTED = "changes_requested"
    REVIEW_COMMENT = "review_comment"
    REVIEW_REPLY = "review_reply"
    REVIEW_DISMISSED = "review_dismissed"
    COMMENT = "comment"
    REVIEW_REQUESTED = "review_requested"
    ASSIGNED = "assigned"
    MENTIONED = "mentioned"
    EDITED = "edited"
    RENAMED = "renamed"
    READY_FOR_REVIEW = "ready_for_review"
    CONVERTED_TO_DRAFT = "converted_to_draft"
    FORCE_PUSHED = "force_pushed"
    BASE_CHANGED = "base_changed"
    CI_FAILED = "ci_failed"
    CI_RUNNING = "ci_running"
    CI_PASSED = "ci_passed"
    READY_TO_MERGE = "ready_to_merge"
    RELEASE = "release"
    OTHER = "other"


class PullRef(NamedTuple):
    repo: str
    number: int

    def __str__(self) -> str:
        return f"{self.repo}#{self.number}"


class Link(BaseModel):
    url: str
    text: str


class Event(BaseModel):
    kind: EventKind
    actor: str = ""
    detail: str = ""
    url: str
    repo: Link
    subject: Link
    details: list[Link] = Field(default_factory=list)
    # Events sharing a group collapse into the newest one, and a group's state is remembered once posted.
    group: str = ""
    state: str = ""
    notification_ids: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class Description:
    """The event worth posting for a notification, if any, and the viewer's own open PR it concerns."""

    event: Event | None
    own_pull: PullRef | None = None

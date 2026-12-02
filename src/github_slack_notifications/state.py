import os
from datetime import date, datetime, timedelta
from typing import Self
lazy from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from github_slack_notifications.events import Event

# Long enough that any overlap between polls has passed, short enough that the file stays small.
REMEMBER_DELIVERED = timedelta(days=14)


class StateError(Exception):
    pass


class Posted(BaseModel):
    channel: str
    ts: str
    event: Event


class ThreadState(BaseModel):
    # Timeline items from here on haven't been looked at yet.
    cursor: datetime
    # What discovery last saw of the thread, so an unchanged one isn't fetched again.
    signature: str = ""
    synced_at: datetime | None = None
    seen_at: datetime
    open: bool = True
    mine: bool = False
    reviewing: bool = False
    head: str = ""
    head_ref: str = ""
    description_edited_at: datetime | None = None
    # The CI result last posted, and the head commits already announced as ready to merge or conflicting.
    ci: str = ""
    ready_at_head: str = ""
    conflict_at_head: str = ""
    slack_ts: str = ""

    @property
    def tells_ci(self) -> bool:
        """Whether its CI is told on its own card: it's your pull request, which alone has a head, and still open."""
        return bool(self.head) and self.mine and self.open

    # Where review requests and the assignment went in Slack, by kind and reviewer, to strike them out if they're
    # taken back.
    posts: dict[str, Posted] = Field(default_factory=dict)


class Watch(BaseModel):
    """How things stood at the last look: which review threads were resolved, and the reactions on your things."""

    # Review thread ID to whether it's resolved.
    resolved: dict[str, bool] = Field(default_factory=dict)
    # Comment, review or description ID to how many of each reaction it has.
    reactions: dict[str, dict[str, int]] = Field(default_factory=dict)


class Subscription(BaseModel):
    id: str
    events_url: str
    expires_at: datetime
    event_types: list[str] = Field(default_factory=list)


class State(BaseModel):
    bootstrapped: bool = False
    inbox_polled_at: datetime | None = None
    inbox_last_modified: str = ""
    inbox_handled: dict[str, datetime] = Field(default_factory=dict)
    discovered_at: datetime | None = None
    threads: dict[str, ThreadState] = Field(default_factory=dict)
    # Events waiting for Slack, kept here so an outage or a restart never loses one.
    outbox: list[Event] = Field(default_factory=list)
    delivered: dict[str, datetime] = Field(default_factory=dict)
    # Only the subscriptions this app made, by pull request URL.
    subscriptions: dict[str, Subscription] = Field(default_factory=dict)
    review_digest_sent_on: date | None = None
    watch: Watch | None = None

    @classmethod
    def load(cls, path: Path) -> Self:
        try:
            return cls.model_validate_json(path.read_bytes())
        except FileNotFoundError:
            return cls()
        except ValidationError as err:
            msg = f"{path} is unreadable, delete it to start over: {err}"
            raise StateError(msg) from err

    def save(self, path: Path) -> None:
        """Replace the file in one step, flushed to disk first, so a crash can't leave it half written."""
        partial = path.with_name(f"{path.name}.partial")
        with partial.open("wb") as f:
            f.write(self.model_dump_json().encode())
            f.flush()
            os.fsync(f.fileno())
        partial.replace(path)

    def forget_old(self, now: datetime) -> None:
        self.delivered = {key: at for key, at in self.delivered.items() if now - at < REMEMBER_DELIVERED}

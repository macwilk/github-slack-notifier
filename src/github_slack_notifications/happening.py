from dataclasses import dataclass
lazy from datetime import datetime

lazy from github_slack_notifications.events import EventKind


@dataclass(frozen=True)
class Happening:
    """Something someone did on a pull request or issue."""

    kind: EventKind
    at: datetime
    actor: str = ""
    url: str = ""
    detail: str = ""

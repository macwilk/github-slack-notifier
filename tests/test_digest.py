from datetime import UTC, date, datetime

import pytest

from github_slack_notifications.digest import due, review_digest
from github_slack_notifications.events import EventKind
from github_slack_notifications.settings import Digest
from tests.support import actor, fake_github

NEW_YORK = Digest(time="09:00", timezone="America/New_York")
MONDAY_9_30_NY = datetime(2026, 6, 1, 13, 30, tzinfo=UTC)


@pytest.mark.parametrize(
    ("now", "last_sent", "want"),
    [
        (MONDAY_9_30_NY, None, True),
        (MONDAY_9_30_NY, date(2026, 5, 29), True),
        (MONDAY_9_30_NY, date(2026, 6, 1), False),
        (datetime(2026, 6, 1, 12, 30, tzinfo=UTC), None, False),
        (datetime(2026, 6, 6, 14, 0, tzinfo=UTC), None, False),
    ],
    ids=["after nine", "after nine, last sent friday", "already sent today", "before nine", "saturday"],
)
def test_due(now: datetime, last_sent: date | None, *, want: bool) -> None:
    assert due(now, NEW_YORK, last_sent) is want


def test_weekends() -> None:
    saturday = datetime(2026, 6, 6, 14, 0, tzinfo=UTC)
    assert due(saturday, Digest(timezone="America/New_York", weekdays_only=False), None)


def test_lists_whats_waiting_oldest_first() -> None:
    def waiting(number: int, created: str) -> dict[str, object]:
        return {
            "url": f"https://github.com/acme/app/pull/{number}",
            "number": number,
            "title": f"Change {number}",
            "createdAt": created,
            "author": actor("kim"),
            "repository": {"nameWithOwner": "acme/app", "url": "https://github.com/acme/app"},
        }

    page = {
        "pageInfo": {"hasNextPage": False, "endCursor": None},
        "nodes": [waiting(9, "2026-05-31T12:00:00Z"), waiting(4, "2026-05-25T12:00:00Z")],
    }
    event = review_digest(fake_github({"graphql:WaitingOnYou": {"data": {"search": page}}}), MONDAY_9_30_NY)
    assert event is not None
    assert (event.kind, event.detail, event.id) == (
        EventKind.REVIEW_DIGEST,
        "2 pull requests",
        "review-digest:2026-06-01",
    )
    assert [d.text for d in event.details] == [
        "acme/app#4 Change 4, from kim, open 7 days",
        "acme/app#9 Change 9, from kim, open 1 days",
    ]


def test_nothing_waiting_means_no_digest() -> None:
    page = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}
    assert review_digest(fake_github({"graphql:WaitingOnYou": {"data": {"search": page}}}), MONDAY_9_30_NY) is None

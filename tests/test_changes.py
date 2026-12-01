import json
from datetime import UTC, datetime

import pytest
lazy import httpx2

from github_slack_notifications.changes import fetch_changes
from github_slack_notifications.events import EventKind
from github_slack_notifications.github import GitHubError
from github_slack_notifications.happening import Happening
from tests.support import NOON, PULL_PAGE, fake_github, notification, respond


def at(day: int) -> datetime:
    return datetime(2026, 5, day, tzinfo=UTC)


def test_collects_edits_and_timeline_events() -> None:
    sent: dict[str, object] = {}

    def graphql(request: httpx2.Request) -> httpx2.Response:
        sent.update(json.loads(request.content)["variables"])
        bot = {"__typename": "Bot", "login": "linter"}
        return respond(
            {
                "data": {
                    "repository": {
                        "issueOrPullRequest": {
                            "url": PULL_PAGE,
                            "lastEditedAt": "2026-05-01T00:00:00Z",
                            "editor": {"__typename": "User", "login": "kim"},
                            "comments": {"nodes": [{"url": "c", "lastEditedAt": None, "editor": None}]},
                            "reviews": {
                                "nodes": [
                                    {
                                        "url": "r",
                                        "lastEditedAt": None,
                                        "editor": None,
                                        "comments": {
                                            "nodes": [
                                                {"url": "rc", "lastEditedAt": "2026-05-02T00:00:00Z", "editor": bot}
                                            ]
                                        },
                                    }
                                ]
                            },
                            "timelineItems": {
                                "nodes": [
                                    {
                                        "__typename": "BaseRefChangedEvent",
                                        "createdAt": "2026-05-03T00:00:00Z",
                                        "actor": {"__typename": "User", "login": "lee"},
                                    }
                                ]
                            },
                        }
                    }
                }
            }
        )

    changes = fetch_changes(fake_github({"/graphql": graphql}), notification(), 7, NOON)
    assert changes == [
        Happening(EventKind.EDITED, at(1), "kim", PULL_PAGE, "Description"),
        Happening(EventKind.EDITED, at(2), "linter[bot]", "rc", "Review comment"),
        Happening(EventKind.BASE_CHANGED, at(3), "lee"),
    ]
    assert sent == {"owner": "acme", "name": "app", "number": 7, "since": "2026-06-01T12:00:00Z"}


def test_graphql_errors_raise() -> None:
    github = fake_github({"/graphql": {"data": None, "errors": [{"message": "Could not resolve"}]}})
    with pytest.raises(GitHubError, match="Could not resolve"):
        fetch_changes(github, notification(), 7, NOON)

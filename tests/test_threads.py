import json
from typing import Any

lazy import httpx2

from github_slack_notifications.events import EventKind
from github_slack_notifications.threads import fetch_pull
from github_slack_notifications.updates import asks_for
from tests.support import NOON, PULL, comment, fake_github, page, pull, respond


def test_later_timeline_pages_ask_for_the_timeline_alone() -> None:
    pages: list[dict[str, Any]] = []

    def next_page(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        pages.append(body)
        return respond({"data": {"resource": {"timelineItems": page([comment("c2", "kim", "Second")])}}})

    first = pull() | {"timelineItems": page([comment("c1", "kim", "First")], next_cursor="p1")}
    gh = fake_github({"graphql:SyncPullRequest": {"data": {"resource": first}}, "graphql:PullRequestPage": next_page})
    fetched = fetch_pull(gh, PULL, NOON, "me", asks_for([EventKind.COMMENT, EventKind.CI_FAILED]))
    assert fetched is not None
    assert fetched.timeline_items is not None
    assert [item.id for item in fetched.timeline_items.nodes] == ["c1", "c2"]
    assert pages[0]["variables"]["after"] == "p1"
    assert "statusCheckRollup" not in pages[0]["query"], "the checks came with the first page"

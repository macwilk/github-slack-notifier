import json

lazy import httpx2

from github_slack_notifications.discover import discover
from tests.support import NOON, PULL, fake_github, respond


def found_pull(rollup: str = "SUCCESS", **fields: object) -> dict[str, object]:
    return {
        "__typename": "PullRequest",
        "url": PULL,
        "updatedAt": NOON.isoformat(),
        "state": "OPEN",
        "headRefOid": "abc",
        "mergeable": "MERGEABLE",
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": rollup}}}]},
        **fields,
    }


def test_runs_each_search_and_merges_the_results() -> None:
    queries: list[str] = []

    def search(request: httpx2.Request) -> httpx2.Response:
        query = json.loads(request.content)["variables"]["query"]
        queries.append(query)
        nodes = [found_pull()] if "author:@me" in query else []
        if query.startswith("involves:@me"):
            nodes = [
                {
                    "__typename": "Issue",
                    "url": "https://github.com/acme/app/issues/3",
                    "updatedAt": NOON.isoformat(),
                    "state": "OPEN",
                },
                {"__typename": "Discussion"},
            ]
        return respond({"data": {"search": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}}})

    found = discover(fake_github({"graphql:Discover": search}), NOON)
    assert queries == [
        "is:pr is:open archived:false author:@me",
        "is:pr is:open archived:false review-requested:@me",
        "is:pr is:open archived:false reviewed-by:@me -author:@me",
        "involves:@me archived:false updated:>=2026-06-01T12:00:00Z",
    ]
    assert sorted(found) == ["https://github.com/acme/app/issues/3", PULL]


def test_follows_pages() -> None:
    def search(request: httpx2.Request) -> httpx2.Response:
        after = json.loads(request.content)["variables"]["after"]
        if after is None:
            page = {"pageInfo": {"hasNextPage": True, "endCursor": "c1"}, "nodes": [found_pull()]}
        else:
            page = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [found_pull(url=f"{PULL}0")]}
        return respond({"data": {"search": page}})

    assert len(discover(fake_github({"graphql:Discover": search}), NOON)) == 2


def signature(query_finding_it: str, rollup: str = "SUCCESS", **fields: object) -> str:
    """Discover a pull request that only the search containing query_finding_it returns, and give its signature."""

    def search(request: httpx2.Request) -> httpx2.Response:
        query = json.loads(request.content)["variables"]["query"]
        nodes = [found_pull(rollup, **fields)] if query_finding_it in query else []
        return respond({"data": {"search": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}}})

    return discover(fake_github({"graphql:Discover": search}), NOON)[PULL].signature


def test_your_pull_requests_signature_changes_with_ci_and_mergeability_too() -> None:
    mine = "author:@me"
    changed = {
        signature(mine, rollup="FAILURE"),
        signature(mine, mergeable="CONFLICTING"),
        signature(mine, headRefOid="d"),
    }
    assert len({signature(mine), *changed}) == 4


def test_others_signatures_leave_out_what_is_only_told_on_yours() -> None:
    theirs = "review-requested:@me"
    assert signature(theirs) == signature(theirs, rollup="FAILURE") == signature(theirs, mergeable="CONFLICTING")
    assert signature(theirs) != signature(theirs, headRefOid="def")


def test_your_own_pull_request_stays_yours_when_another_search_finds_it_too() -> None:
    def search(request: httpx2.Request) -> httpx2.Response:
        query = json.loads(request.content)["variables"]["query"]
        nodes = [found_pull()] if "author:@me" in query or query.startswith("involves:@me") else []
        return respond({"data": {"search": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}}})

    assert discover(fake_github({"graphql:Discover": search}), NOON)[PULL].mine

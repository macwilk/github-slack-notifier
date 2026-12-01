import json

import pytest
lazy import httpx2

from github_slack_notifications.events import EventKind, Link, PullRef
from github_slack_notifications.merge import ready_to_merge
from tests.support import PULL_PAGE, fake_github, respond

REPO_LINK = Link(url="https://github.com/acme/app", text="acme/app")
PULL = PullRef("acme/app", 7)


def answer(**overrides: object) -> dict[str, object]:
    pr = {
        "url": PULL_PAGE,
        "number": 7,
        "title": "Add the widget",
        "state": "OPEN",
        "isDraft": False,
        "reviewDecision": "APPROVED",
        "mergeStateStatus": "CLEAN",
        "headRefOid": "abc123",
        "latestOpinionatedReviews": {"nodes": []},
        **overrides,
    }
    return {"data": {"repository": {"pullRequest": pr}}}


def test_an_approved_clean_pull_is_ready_once_per_head_commit() -> None:
    sent: dict[str, object] = {}

    def graphql(request: httpx2.Request) -> httpx2.Response:
        sent.update(json.loads(request.content)["variables"])
        return respond(answer())

    event = ready_to_merge(fake_github({"/graphql": graphql}), PULL, REPO_LINK)
    assert event is not None
    assert (event.kind, event.subject.text, event.group, event.state) == (
        EventKind.READY_TO_MERGE,
        "#7 Add the widget",
        f"merge:{PULL_PAGE}",
        "abc123",
    )
    assert sent == {"owner": "acme", "name": "app", "number": 7}


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"reviewDecision": "REVIEW_REQUIRED"}, id="awaiting review"),
        pytest.param({"reviewDecision": "CHANGES_REQUESTED"}, id="changes requested"),
        pytest.param({"mergeStateStatus": "BLOCKED"}, id="blocked"),
        pytest.param({"mergeStateStatus": "UNSTABLE"}, id="a check failing"),
        pytest.param({"mergeStateStatus": "DIRTY"}, id="conflicts"),
        pytest.param({"mergeStateStatus": "BEHIND"}, id="behind its base"),
        pytest.param({"isDraft": True}, id="draft"),
        pytest.param({"state": "MERGED"}, id="already merged"),
        pytest.param({"reviewDecision": None}, id="unreviewed where reviews are optional"),
        pytest.param(
            {
                "reviewDecision": None,
                "latestOpinionatedReviews": {"nodes": [{"state": "APPROVED"}, {"state": "CHANGES_REQUESTED"}]},
            },
            id="split verdicts where reviews are optional",
        ),
    ],
)
def test_not_ready(overrides: dict[str, object]) -> None:
    assert ready_to_merge(fake_github({"/graphql": answer(**overrides)}), PULL, REPO_LINK) is None


def test_approval_counts_where_reviews_are_optional() -> None:
    approved = answer(reviewDecision=None, latestOpinionatedReviews={"nodes": [{"state": "APPROVED"}]})
    assert ready_to_merge(fake_github({"/graphql": approved}), PULL, REPO_LINK) is not None


def test_waits_for_github_to_work_out_the_merge_state() -> None:
    answers = iter([answer(mergeStateStatus="UNKNOWN"), answer()])
    naps: list[float] = []
    github = fake_github({"/graphql": lambda _: respond(next(answers))})
    assert ready_to_merge(github, PULL, REPO_LINK, sleep=naps.append) is not None
    assert naps == [2.0]


def test_gives_up_while_the_merge_state_stays_unknown() -> None:
    asked = 0

    def graphql(_: httpx2.Request) -> httpx2.Response:
        nonlocal asked
        asked += 1
        return respond(answer(mergeStateStatus="UNKNOWN"))

    assert ready_to_merge(fake_github({"/graphql": graphql}), PULL, REPO_LINK, sleep=lambda _: None) is None
    assert asked == 3

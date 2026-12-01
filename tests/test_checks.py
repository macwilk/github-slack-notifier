import pytest
lazy import httpx2

from github_slack_notifications.checks import RUN_TITLE, describe_checks
from github_slack_notifications.events import Description, EventKind
from tests.support import NOON, PULL_PAGE, REPO, fake_github, minutes, notification, respond

SHA = "abc123"


def pull(**overrides: object) -> list[dict[str, object]]:
    return [
        {
            "number": 7,
            "title": "Add the widget",
            "html_url": PULL_PAGE,
            "user": {"login": "me"},
            "head": {"sha": SHA},
            **overrides,
        }
    ]


def check(run_id: int, name: str, conclusion: str | None, suite: int = 1) -> dict[str, object]:
    return {
        "id": run_id,
        "name": name,
        "html_url": f"https://github.com/{REPO}/runs/{run_id}",
        "status": "completed" if conclusion else "in_progress",
        "conclusion": conclusion,
        "check_suite": {"id": suite},
    }


def workflow(run_id: int, name: str, suite: int, workflow_id: int = 1) -> dict[str, object]:
    return {"id": run_id, "name": name, "workflow_id": workflow_id, "event": "pull_request", "check_suite_id": suite}


def describe(
    checks: object,
    workflows: list[dict[str, object]] | None = None,
    *,
    pulls: object = None,
    ignored: frozenset[str] = frozenset(),
    branch: str = "add-widget",
) -> Description:
    github = fake_github(
        {
            f"/repos/{REPO}/pulls": pull() if pulls is None else pulls,
            f"/repos/{REPO}/commits/{SHA}/check-runs": checks if callable(checks) else {"check_runs": checks},
            f"/repos/{REPO}/actions/runs": {"workflow_runs": workflows or []},
        }
    )
    n = notification({"title": f"CI workflow run completed for {branch} branch", "type": "CheckSuite"})
    return describe_checks(github, n, ignored=ignored)


def summary(d: Description) -> tuple[EventKind, str] | None:
    return (d.event.kind, d.event.detail) if d.event else None


def test_reads_the_branch_from_the_title() -> None:
    match = RUN_TITLE.match("Deploy preview workflow run failed for feature/x-y branch")
    assert match is not None
    assert match["branch"] == "feature/x-y"


def test_counts_passing_failing_and_running_checks() -> None:
    assert summary(describe([check(1, "build", "success"), check(2, "lint", "failure")])) == (
        EventKind.CI_FAILED,
        "1 of 2 checks",
    )
    assert summary(describe([check(1, "build", "success"), check(2, "lint", None)])) == (
        EventKind.CI_RUNNING,
        "1 of 2 checks done",
    )
    assert summary(describe([check(1, "build", "success"), check(2, "docs", "skipped")])) == (
        EventKind.CI_PASSED,
        "1 checks",
    )


def test_links_failed_checks_and_groups_by_pull() -> None:
    d = describe([check(1, "build", "success"), check(2, "lint", "failure")])
    assert d.event is not None
    assert [link.text for link in d.event.details] == ["lint"]
    assert (d.event.group, d.event.state) == (f"ci:{PULL_PAGE}", "ci_failed")
    assert str(d.own_pull) == "acme/app#7"


def test_follows_pages_of_check_runs() -> None:
    def checks(request: httpx2.Request) -> httpx2.Response:
        if request.url.params.get("page") == "2":
            return respond({"check_runs": [check(2, "lint", "failure")]})
        next_page = f'<{request.url.copy_merge_params({"page": "2"})}>; rel="next"'
        return respond({"check_runs": [check(1, "build", "success")]}, headers={"Link": next_page})

    assert summary(describe(checks)) == (EventKind.CI_FAILED, "1 of 2 checks")


def test_looks_the_branch_up_by_owner() -> None:
    seen: list[str] = []

    def pulls(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.url.params["head"])
        return respond(pull())

    describe([check(1, "build", "success")], branch="fix/a&b", pulls=pulls)
    assert seen == ["acme:fix/a&b"]


def test_leaves_out_ignored_workflows_and_checks() -> None:
    d = describe(
        [
            check(1, "build", "success", suite=1),
            check(2, "spelling", "failure", suite=2),
            check(3, "lint", "failure", suite=3),
        ],
        [workflow(10, "CI", 1, 1), workflow(20, "Spell check", 2, 2), workflow(30, "Lint", 3, 3)],
        ignored=frozenset({"spell check", "lint"}),
    )
    assert summary(d) == (EventKind.CI_PASSED, "1 checks")


def test_counts_only_the_newest_run_of_each_check() -> None:
    d = describe(
        [
            check(20, "build", "success", suite=2),
            check(11, "gate", "failure", suite=1),
            check(10, "build", "cancelled", suite=1),
            check(31, "review", "success", suite=3),
            check(30, "review", "failure", suite=3),
        ],
        [workflow(200, "CI", 2), workflow(100, "CI", 1)],
    )
    assert summary(d) == (EventKind.CI_PASSED, "2 checks")


@pytest.mark.parametrize(
    "pulls",
    [
        pytest.param(pull(user={"login": "kim"}), id="someone else's"),
        pytest.param(pull(closed_at=(NOON - minutes(90)).isoformat()), id="closed well before the run"),
        pytest.param([], id="no pull"),
    ],
)
def test_ignores_runs_not_on_your_pull(pulls: object) -> None:
    assert describe([check(1, "build", "success")], pulls=pulls) == Description(None)


def test_a_run_just_after_closing_still_counts_but_isnt_checked_for_merging() -> None:
    d = describe([check(1, "build", "success")], pulls=pull(closed_at=(NOON - minutes(10)).isoformat()))
    assert summary(d) == (EventKind.CI_PASSED, "1 checks")
    assert d.own_pull is None

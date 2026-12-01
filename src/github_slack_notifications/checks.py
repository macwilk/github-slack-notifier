import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import urlencode
lazy from collections.abc import Collection

from pydantic import BaseModel, TypeAdapter

from github_slack_notifications.events import Description, Event, EventKind, Link, PullRef
from github_slack_notifications.github import GitHub, GitHubError, Notification, User

RUN_TITLE = re.compile(r"^.+? workflow run \w+ for (?P<branch>.+) branch$")
# A run that finishes this soon after its pull request closed still belongs to it.
CLOSED_PULL_GRACE = timedelta(hours=1)
NOT_COUNTED = frozenset({"skipped", "neutral"})


class _Head(BaseModel):
    sha: str


class _Pull(BaseModel):
    number: int
    title: str
    html_url: str
    user: User
    head: _Head
    closed_at: datetime | None = None


class _CheckSuite(BaseModel):
    id: int


class _CheckRun(BaseModel):
    id: int
    name: str
    html_url: str
    status: str
    conclusion: str | None = None
    check_suite: _CheckSuite


class _CheckRunPage(BaseModel):
    check_runs: list[_CheckRun]


class _WorkflowRun(BaseModel):
    id: int
    name: str
    workflow_id: int
    event: str
    check_suite_id: int


class _WorkflowRunPage(BaseModel):
    workflow_runs: list[_WorkflowRun]


@dataclass(frozen=True)
class Workflow:
    name: str
    rerun_since: bool


NOT_A_WORKFLOW = Workflow(name="", rerun_since=False)

_PULLS = TypeAdapter(list[_Pull])
_CHECK_RUN_PAGE = TypeAdapter(_CheckRunPage)
_WORKFLOW_RUN_PAGE = TypeAdapter(_WorkflowRunPage)


def describe_checks(gh: GitHub, n: Notification, *, ignored: Collection[str]) -> Description:
    """Report how the checks on the PR stand, if the run is on a branch with a PR of your own.

    ignored holds lowercase workflow or check names left out of the summary.
    """
    if (title := RUN_TITLE.match(n.subject.title)) is None:
        msg = f"unrecognized workflow run title {n.subject.title!r}"
        raise GitHubError(msg)
    pull = pull_for_branch(gh, n, title["branch"])
    if pull is None or pull.user.login != gh.login:
        return Description(None)

    counted = [
        run
        for workflow, run in latest_check_runs(gh, n.repository.full_name, pull.head.sha)
        if run.name.lower() not in ignored and workflow.name.lower() not in ignored
        if not (run.status == "completed" and run.conclusion in NOT_COUNTED)
    ]
    failed = [run for run in counted if run.status == "completed" and run.conclusion != "success"]
    done = sum(run.status == "completed" for run in counted)
    if failed:
        kind, detail = EventKind.CI_FAILED, f"{len(failed)} of {len(counted)} checks"
    elif done < len(counted):
        kind, detail = EventKind.CI_RUNNING, f"{done} of {len(counted)} checks done"
    else:
        kind, detail = EventKind.CI_PASSED, f"{len(counted)} checks"

    event = Event(
        kind=kind,
        detail=detail,
        url=f"{pull.html_url}/checks",
        repo=Link(url=n.repository.html_url, text=n.repository.full_name),
        subject=Link(url=pull.html_url, text=f"#{pull.number} {pull.title}"),
        details=[Link(url=run.html_url, text=run.name) for run in failed],
        group=f"ci:{pull.html_url}",
        state=kind.value,
    )
    own_pull = PullRef(n.repository.full_name, pull.number) if pull.closed_at is None else None
    return Description(event, own_pull)


def pull_for_branch(gh: GitHub, n: Notification, branch: str) -> _Pull | None:
    owner = n.repository.full_name.partition("/")[0]
    query = urlencode({"head": f"{owner}:{branch}", "state": "all", "per_page": 1})
    pulls = gh.get(f"{gh.api_url}/repos/{n.repository.full_name}/pulls?{query}", _PULLS)
    if not pulls:
        return None
    pull = pulls[0]
    if pull.closed_at is not None and pull.closed_at < n.updated_at - CLOSED_PULL_GRACE:
        # An older PR that used the same branch name, like a past release branch.
        return None
    return pull


def latest_check_runs(gh: GitHub, repo: str, sha: str) -> list[tuple[Workflow, _CheckRun]]:
    """List the newest run of each check on sha, leaving out workflow runs that were run again since."""
    runs = [
        run
        for page in gh.pages(f"{gh.api_url}/repos/{repo}/commits/{sha}/check-runs?per_page=100")
        for run in _CHECK_RUN_PAGE.validate_json(page.content).check_runs
    ]
    workflows = workflows_by_suite(gh, repo, sha)
    newest: dict[tuple[str, str], tuple[Workflow, _CheckRun]] = {}
    for run in runs:
        workflow = workflows.get(run.check_suite.id, NOT_A_WORKFLOW)
        key = (workflow.name, run.name)
        if not workflow.rerun_since and (key not in newest or run.id > newest[key][1].id):
            newest[key] = (workflow, run)
    return list(newest.values())


def workflows_by_suite(gh: GitHub, repo: str, sha: str) -> dict[int, Workflow]:
    runs = [
        run
        for page in gh.pages(f"{gh.api_url}/repos/{repo}/actions/runs?head_sha={sha}&per_page=100")
        for run in _WORKFLOW_RUN_PAGE.validate_json(page.content).workflow_runs
    ]
    latest: dict[tuple[int, str], int] = {}
    for run in runs:
        key = (run.workflow_id, run.event)
        latest[key] = max(latest.get(key, run.id), run.id)
    return {
        run.check_suite_id: Workflow(name=run.name, rerun_since=run.id < latest[(run.workflow_id, run.event)])
        for run in runs
    }

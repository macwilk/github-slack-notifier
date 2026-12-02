from dataclasses import dataclass

from github_slack_notifications.events import EventKind, Link
from github_slack_notifications.threads import Check, CheckRun, Rollup

FAILED_CONCLUSIONS = frozenset({"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"})
UNCOUNTED_CONCLUSIONS = frozenset({"SKIPPED", "NEUTRAL"})
FAILED_STATES = frozenset({"FAILURE", "ERROR"})
WAITING_STATES = frozenset({"PENDING", "EXPECTED"})


@dataclass(frozen=True)
class CiResult:
    kind: EventKind
    detail: str
    failed: list[Link]


def _name(check: Check) -> str:
    return check.name if isinstance(check, CheckRun) else check.context


def _workflow(check: Check) -> str:
    if isinstance(check, CheckRun) and check.check_suite and check.check_suite.workflow_run:
        return check.check_suite.workflow_run.workflow.name
    return ""


def _outcome(check: Check) -> str:
    if isinstance(check, CheckRun):
        if check.status != "COMPLETED":
            return "running"
        if check.conclusion in UNCOUNTED_CONCLUSIONS:
            return "uncounted"
        return "failed" if check.conclusion in FAILED_CONCLUSIONS else "passed"
    if check.state in WAITING_STATES:
        return "running"
    return "failed" if check.state in FAILED_STATES else "passed"


def _link(check: Check) -> Link:
    url = check.details_url if isinstance(check, CheckRun) else check.target_url
    return Link(url=url or "", text=_name(check), note=_workflow(check))


def summarize(rollup: Rollup | None, ignored: frozenset[str]) -> CiResult | None:
    """Sum up a commit's checks and commit statuses, leaving out ignored ones, or None if it has none."""
    if rollup is None:
        return None
    outcomes = [
        (check, outcome)
        for check in rollup.contexts.nodes
        if _name(check).lower() not in ignored and _workflow(check).lower() not in ignored
        if (outcome := _outcome(check)) != "uncounted"
    ]
    if not outcomes:
        return None
    total = len(outcomes)
    failed = [_link(check) for check, outcome in outcomes if outcome == "failed"]
    running = sum(outcome == "running" for _, outcome in outcomes)
    if failed:
        return CiResult(EventKind.CI_FAILED, f"{len(failed)} of {total} checks", failed)
    if running:
        return CiResult(EventKind.CI_RUNNING, f"{total - running} of {total} checks done", [])
    return CiResult(EventKind.CI_PASSED, f"{total} checks", [])

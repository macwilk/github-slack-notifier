import time
lazy from collections.abc import Callable

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from pydantic.alias_generators import to_camel

from github_slack_notifications.events import Event, EventKind, Link, PullRef
lazy from github_slack_notifications.github import GitHub

QUERY = """
query MergeReadiness($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      url number title state isDraft reviewDecision mergeStateStatus headRefOid
      latestOpinionatedReviews(first: 100) { nodes { state } }
    }
  }
}
"""

MERGEABLE = frozenset({"CLEAN", "HAS_HOOKS"})
# GitHub works out the merge state in the background after a push and reports UNKNOWN until it's done.
UNKNOWN_RETRIES = 2
UNKNOWN_RETRY_SECONDS = 2.0


class _Node(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, validate_by_name=True)


class _Review(_Node):
    state: str


class _Reviews(_Node):
    nodes: list[_Review]


class _Pull(_Node):
    url: str
    number: int
    title: str
    state: str
    is_draft: bool
    review_decision: str | None = None
    merge_state_status: str
    head_ref_oid: str
    latest_opinionated_reviews: _Reviews = Field(default_factory=lambda: _Reviews(nodes=[]))

    @property
    def approved(self) -> bool:
        """Approved, including on repos that merge without a required review, where GitHub gives no decision."""
        if self.review_decision is not None:
            return self.review_decision == "APPROVED"
        verdicts = {r.state for r in self.latest_opinionated_reviews.nodes}
        return "APPROVED" in verdicts and "CHANGES_REQUESTED" not in verdicts

    @property
    def ready(self) -> bool:
        return self.state == "OPEN" and not self.is_draft and self.merge_state_status in MERGEABLE and self.approved


class _Repository(_Node):
    pull_request: _Pull


class _Data(_Node):
    repository: _Repository


_DATA = TypeAdapter(_Data)


def ready_to_merge(
    gh: GitHub, pull: PullRef, repo: Link, *, sleep: Callable[[float], None] = time.sleep
) -> Event | None:
    """Return a ready-to-merge event for pull if it is one, grouped so it's posted once per head commit."""
    owner, _, name = pull.repo.partition("/")
    variables = {"owner": owner, "name": name, "number": pull.number}
    pr = gh.graphql(QUERY, variables, _DATA).repository.pull_request
    for _ in range(UNKNOWN_RETRIES):
        if pr.merge_state_status != "UNKNOWN":
            break
        sleep(UNKNOWN_RETRY_SECONDS)
        pr = gh.graphql(QUERY, variables, _DATA).repository.pull_request
    if not pr.ready:
        return None
    return Event(
        kind=EventKind.READY_TO_MERGE,
        url=pr.url,
        repo=repo,
        subject=Link(url=pr.url, text=f"#{pr.number} {pr.title}"),
        group=f"merge:{pr.url}",
        state=pr.head_ref_oid,
    )

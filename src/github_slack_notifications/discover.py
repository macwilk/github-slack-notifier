lazy from datetime import datetime

from pydantic import Field, TypeAdapter

from github_slack_notifications.github import GitHub, rfc3339
from github_slack_notifications.threads import Node, Searched, search_all

QUERY = """
query Discover($query: String!, $after: String) {
  search(type: ISSUE, query: $query, first: 100, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes {
      __typename
      ... on Issue { url updatedAt state }
      ... on PullRequest {
        url updatedAt state headRefOid mergeable
        commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
      }
    }
  }
}
"""

OPEN_PULLS = "is:pr is:open archived:false"
WAITING_ON_YOU = f"{OPEN_PULLS} review-requested:@me"


class _RollupState(Node):
    state: str


class _HeadCommit(Node):
    status_check_rollup: _RollupState | None = None


class _HeadCommitNode(Node):
    commit: _HeadCommit


class _HeadCommits(Node):
    nodes: list[_HeadCommitNode]


class Found(Node):
    typename: str = Field(alias="__typename")
    # Set for your own pull requests, the only ones whose CI and merge state are told.
    mine: bool = False
    url: str = ""
    updated_at: datetime | None = None
    state: str = ""
    head_ref_oid: str = ""
    mergeable: str = ""
    commits: _HeadCommits | None = None

    @property
    def signature(self) -> str:
        """What changes whenever the thread has news, including CI that doesn't touch the thread's own updated_at."""
        updated = self.updated_at.isoformat() if self.updated_at else ""
        if not self.mine:
            return f"{updated}|{self.state}|{self.head_ref_oid}"
        commit = self.commits.nodes[-1].commit if self.commits and self.commits.nodes else None
        rollup = commit.status_check_rollup.state if commit and commit.status_check_rollup else ""
        return f"{updated}|{self.state}|{self.head_ref_oid}|{rollup}|{self.mergeable}"


_SEARCH = TypeAdapter(Searched[Found])


def discover(gh: GitHub, since: datetime) -> dict[str, Found]:
    """Find every pull request and issue that concerns you and might have news since a moment.

    Your open pull requests and the ones waiting on your review are always included, because their CI and
    merge state can change without the thread itself being updated.
    """
    yours = [f.model_copy(update={"mine": True}) for f in _search(gh, f"{OPEN_PULLS} author:@me")]
    others = (
        WAITING_ON_YOU,
        f"{OPEN_PULLS} reviewed-by:@me -author:@me",
        f"involves:@me archived:false updated:>={rfc3339(since)}",
    )
    found = {f.url: f for query in others for f in _search(gh, query)}
    return found | {f.url: f for f in yours}


def _search(gh: GitHub, query: str) -> list[Found]:
    found = search_all(gh, QUERY, {"query": query}, _SEARCH)
    return [f for f in found if f.typename in {"PullRequest", "Issue"} and f.url]

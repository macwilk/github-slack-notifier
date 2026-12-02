from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal, override

from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter
from pydantic.alias_generators import to_camel

from github_slack_notifications.events import Link
from github_slack_notifications.github import GitHub, rfc3339

ACTOR = "fragment Actor on Actor { __typename login }"

ITEM_FIELDS = """
  __typename
  ... on IssueComment { id url createdAt author { ...Actor } body }
  ... on AssignedEvent { id createdAt actor { ...Actor } assignee { ... on User { login } } }
  ... on UnassignedEvent { id createdAt actor { ...Actor } assignee { ... on User { login } } }
  ... on ClosedEvent { id createdAt actor { ...Actor } }
  ... on ReopenedEvent { id createdAt actor { ...Actor } }
  ... on RenamedTitleEvent { id createdAt actor { ...Actor } currentTitle }
"""

PULL_ITEM_FIELDS = """
  ... on PullRequestReview {
    id url createdAt submittedAt state body author { ...Actor }
    comments(first: 50) {
      nodes { url body path line originalLine replyTo { author { ...Actor } } }
    }
  }
  ... on ReviewRequestedEvent {
    id createdAt actor { ...Actor }
    requestedReviewer { __typename ... on User { login } ... on Team { combinedSlug } }
  }
  ... on ReviewRequestRemovedEvent {
    id createdAt actor { ...Actor }
    requestedReviewer { __typename ... on User { login } ... on Team { combinedSlug } }
  }
  ... on AddedToMergeQueueEvent { id createdAt actor { ...Actor } }
  ... on RemovedFromMergeQueueEvent { id createdAt actor { ...Actor } reason }
  ... on AutoMergeEnabledEvent { id createdAt actor { ...Actor } }
  ... on AutoMergeDisabledEvent { id createdAt actor { ...Actor } reason }
  ... on MergedEvent { id createdAt actor { ...Actor } }
  ... on ReadyForReviewEvent { id createdAt actor { ...Actor } }
  ... on ConvertToDraftEvent { id createdAt actor { ...Actor } }
  ... on BaseRefChangedEvent { id createdAt actor { ...Actor } }
  ... on HeadRefForcePushedEvent { id createdAt actor { ...Actor } }
  ... on ReviewDismissedEvent { id createdAt actor { ...Actor } review { author { ...Actor } } }
"""

THREAD_FIELDS = """
  url number title state updatedAt lastEditedAt
  editor { ...Actor }
  author { ...Actor }
  repository { nameWithOwner url }
  assignees(first: 20) { nodes { login } }
  viewerSubscription
"""

PULL_QUERY = f"""
query SyncPullRequest(
  $url: URI!
  $since: DateTime!
  $viewer: String!
  $items: [PullRequestTimelineItemsItemType!]!
  $timeline: Boolean!
  $ci: Boolean!
  $commits: Boolean!
) {{
  resource(url: $url) {{
    ... on PullRequest {{
      {THREAD_FIELDS}
      isDraft headRefName baseRefName headRefOid mergeable mergeStateStatus reviewDecision
      reviewRequests(first: 20) {{
        nodes {{ requestedReviewer {{ __typename ... on User {{ login }} ... on Team {{ combinedSlug }} }} }}
      }}
      viewerReviews: reviews(author: $viewer, first: 1) {{ totalCount }}
      latestOpinionatedReviews(first: 50) {{ nodes {{ state }} }}
      recentCommits: commits(last: 30) @include(if: $commits) {{
        nodes {{ commit {{ oid abbreviatedOid messageHeadline url author {{ name user {{ login }} }} }} }}
      }}
      commits(last: 1) {{
        nodes {{
          commit {{
            statusCheckRollup {{
              state
              contexts(first: 100) @include(if: $ci) {{
                nodes {{
                  __typename
                  ... on CheckRun {{
                    name status conclusion detailsUrl
                    checkSuite {{ workflowRun {{ workflow {{ name }} }} }}
                  }}
                  ... on StatusContext {{ context state targetUrl }}
                }}
              }}
            }}
          }}
        }}
      }}
      timelineItems(since: $since, first: 100, itemTypes: $items) @include(if: $timeline) {{
        pageInfo {{ hasNextPage endCursor }}
        nodes {{ {ITEM_FIELDS} {PULL_ITEM_FIELDS} }}
      }}
    }}
  }}
}}
{ACTOR}
"""

ISSUE_QUERY = f"""
query SyncIssue(
  $url: URI!
  $since: DateTime!
  $items: [IssueTimelineItemsItemType!]!
  $timeline: Boolean!
) {{
  resource(url: $url) {{
    ... on Issue {{
      {THREAD_FIELDS}
      timelineItems(since: $since, first: 100, itemTypes: $items) @include(if: $timeline) {{
        pageInfo {{ hasNextPage endCursor }}
        nodes {{ {ITEM_FIELDS} }}
      }}
    }}
  }}
}}
{ACTOR}
"""

# Pages after the first, asking for the timeline alone.
PULL_PAGE_QUERY = f"""
query PullRequestPage($url: URI!, $since: DateTime!, $after: String!, $items: [PullRequestTimelineItemsItemType!]!) {{
  resource(url: $url) {{
    ... on PullRequest {{
      timelineItems(since: $since, first: 100, after: $after, itemTypes: $items) {{
        pageInfo {{ hasNextPage endCursor }}
        nodes {{ {ITEM_FIELDS} {PULL_ITEM_FIELDS} }}
      }}
    }}
  }}
}}
{ACTOR}
"""

ISSUE_PAGE_QUERY = f"""
query IssuePage($url: URI!, $since: DateTime!, $after: String!, $items: [IssueTimelineItemsItemType!]!) {{
  resource(url: $url) {{
    ... on Issue {{
      timelineItems(since: $since, first: 100, after: $after, itemTypes: $items) {{
        pageInfo {{ hasNextPage endCursor }}
        nodes {{ {ITEM_FIELDS} }}
      }}
    }}
  }}
}}
{ACTOR}
"""


class Node(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, validate_by_name=True)


class Actor(Node):
    typename: str = Field(alias="__typename")
    login: str

    @property
    def name(self) -> str:
        """The login as GitHub shows it on the web, where apps carry a [bot] suffix."""
        return f"{self.login}[bot]" if self.typename == "Bot" else self.login


def name_of(actor: Actor | None) -> str:
    return actor.name if actor is not None else "ghost"


class Login(Node):
    login: str


class Logins(Node):
    nodes: list[Login | None]

    @property
    def names(self) -> set[str]:
        return {n.login.lower() for n in self.nodes if n is not None}


class Reviewer(Node):
    typename: str = Field(alias="__typename")
    login: str = ""
    combined_slug: str = ""


class ReviewRequest(Node):
    requested_reviewer: Reviewer | None = None


class ReviewRequests(Node):
    nodes: list[ReviewRequest]


class Repo(Node):
    name_with_owner: str
    url: str


def is_pull(url: str) -> bool:
    """Tell a pull request's URL from an issue's."""
    return "/pull/" in url


@dataclass(frozen=True)
class Marks:
    """What shows a thread has news: when it was updated, its state, and on a pull request its head, CI and merge."""

    updated_at: datetime | None
    state: str
    head: str = ""
    rollup: str = ""
    mergeable: str = ""

    def signature(self, *, yours: bool) -> str:
        """Sum the marks up, CI and merge state only on your own pull requests, the only ones they're told on."""
        updated = self.updated_at.isoformat() if self.updated_at else ""
        if not yours:
            return f"{updated}|{self.state}|{self.head}"
        return f"{updated}|{self.state}|{self.head}|{self.rollup}|{self.mergeable}"


class Parent(Node):
    """A pull request or issue, as every event on it names it."""

    url: str
    number: int
    title: str
    repository: Repo
    author: Actor | None = None
    head_ref_name: str = ""
    base_ref_name: str = ""

    def about(self) -> dict[str, object]:
        """Give the fields an event on it carries: its repo, its number and title, and its branches."""
        branch = f"{self.head_ref_name} into {self.base_ref_name}" if self.base_ref_name else self.head_ref_name
        return {
            "repo": Link(url=self.repository.url, text=self.repository.name_with_owner),
            "subject": Link(url=self.url, text=f"#{self.number} {self.title}"),
            "branch": branch,
        }


class Located(Node):
    """Somewhere in a pull request's diff."""

    path: str = ""
    line: int | None = None
    original_line: int | None = None

    @property
    def location(self) -> str:
        line = self.line or self.original_line
        return f"{self.path}:{line}" if self.path and line else self.path


class Comment(Node):
    typename: Literal["IssueComment"] = Field(alias="__typename")
    id: str
    url: str
    created_at: datetime
    author: Actor | None = None
    body: str = ""


class ReplyTarget(Node):
    author: Actor | None = None


class ReviewComment(Located):
    url: str
    body: str = ""
    reply_to: ReplyTarget | None = None


class ReviewComments(Node):
    nodes: list[ReviewComment]


class Review(Node):
    typename: Literal["PullRequestReview"] = Field(alias="__typename")
    id: str
    url: str
    created_at: datetime
    submitted_at: datetime | None = None
    state: str
    body: str = ""
    author: Actor | None = None
    comments: ReviewComments


class ReviewRequested(Node):
    typename: Literal["ReviewRequestedEvent", "ReviewRequestRemovedEvent"] = Field(alias="__typename")
    id: str
    created_at: datetime
    actor: Actor | None = None
    requested_reviewer: Reviewer | None = None


class Assignee(Node):
    # Empty for anything but a person, like a bot or a mannequin.
    login: str = ""


class Assigned(Node):
    typename: Literal["AssignedEvent", "UnassignedEvent"] = Field(alias="__typename")
    id: str
    created_at: datetime
    actor: Actor | None = None
    assignee: Assignee | None = None


class Renamed(Node):
    typename: Literal["RenamedTitleEvent"] = Field(alias="__typename")
    id: str
    created_at: datetime
    actor: Actor | None = None
    current_title: str = ""


class DismissedReview(Node):
    author: Actor | None = None


class ReviewDismissed(Node):
    typename: Literal["ReviewDismissedEvent"] = Field(alias="__typename")
    id: str
    created_at: datetime
    actor: Actor | None = None
    review: DismissedReview | None = None


class Happened(Node):
    """A timeline event whose only detail is who did it and when."""

    typename: Literal[
        "MergedEvent",
        "ClosedEvent",
        "ReopenedEvent",
        "ReadyForReviewEvent",
        "ConvertToDraftEvent",
        "BaseRefChangedEvent",
        "HeadRefForcePushedEvent",
    ] = Field(alias="__typename")
    id: str
    created_at: datetime
    actor: Actor | None = None


class Merging(Node):
    """Merge queue and auto-merge changes, with GitHub's reason when it took a pull request out of either."""

    typename: Literal[
        "AddedToMergeQueueEvent", "RemovedFromMergeQueueEvent", "AutoMergeEnabledEvent", "AutoMergeDisabledEvent"
    ] = Field(alias="__typename")
    id: str
    created_at: datetime
    actor: Actor | None = None
    reason: str | None = None


type Item = Annotated[
    Comment | Review | ReviewRequested | Assigned | Renamed | ReviewDismissed | Happened | Merging,
    Field(discriminator="typename"),
]


class PageInfo(Node):
    has_next_page: bool
    end_cursor: str | None = None


class Timeline(Node):
    page_info: PageInfo
    nodes: list[Item]


class CheckRunWorkflow(Node):
    name: str


class CheckRunWorkflowRun(Node):
    workflow: CheckRunWorkflow


class CheckSuite(Node):
    workflow_run: CheckRunWorkflowRun | None = None


class CheckRun(Node):
    typename: Literal["CheckRun"] = Field(alias="__typename")
    name: str
    status: str
    conclusion: str | None = None
    details_url: str | None = None
    check_suite: CheckSuite | None = None


class StatusContext(Node):
    typename: Literal["StatusContext"] = Field(alias="__typename")
    context: str
    state: str
    target_url: str | None = None


type Check = Annotated[CheckRun | StatusContext, Field(discriminator="typename")]


class Checks(Node):
    nodes: list[Check]


class Rollup(Node):
    state: str = ""
    contexts: Checks = Checks(nodes=[])


class Commit(Node):
    status_check_rollup: Rollup | None = None


class GitActor(Node):
    name: str | None = None
    user: Login | None = None

    @property
    def login(self) -> str:
        """The GitHub account behind a commit, or the name it was written under, as with apps."""
        return self.user.login if self.user else self.name or "ghost"


class PushedCommit(Node):
    oid: str
    abbreviated_oid: str
    message_headline: str
    url: str
    author: GitActor | None = None


class PushedCommitNode(Node):
    commit: PushedCommit


class PushedCommits(Node):
    nodes: list[PushedCommitNode]


class CommitNode(Node):
    commit: Commit


class Commits(Node):
    nodes: list[CommitNode]


class Count(Node):
    total_count: int


class Verdict(Node):
    state: str


class Verdicts(Node):
    nodes: list[Verdict]


class Thread(Parent):
    state: str
    updated_at: datetime | None = None
    last_edited_at: datetime | None = None
    editor: Actor | None = None
    assignees: Logins
    viewer_subscription: str | None = None
    # None when no kind wanted needs the timeline, so it wasn't asked for.
    timeline_items: Timeline | None = None

    def signature(self, *, yours: bool) -> str:
        return Marks(self.updated_at, self.state).signature(yours=yours)


class PullRequest(Thread):
    is_draft: bool
    head_ref_name: str
    head_ref_oid: str
    mergeable: str
    merge_state_status: str
    review_decision: str | None = None
    review_requests: ReviewRequests
    viewer_reviews: Count
    latest_opinionated_reviews: Verdicts
    commits: Commits = Commits(nodes=[])
    recent_commits: PushedCommits = PushedCommits(nodes=[])

    @property
    def rollup(self) -> Rollup | None:
        return self.commits.nodes[-1].commit.status_check_rollup if self.commits.nodes else None

    @override
    def signature(self, *, yours: bool) -> str:
        rollup = self.rollup.state if self.rollup else ""
        return Marks(self.updated_at, self.state, self.head_ref_oid, rollup, self.mergeable).signature(yours=yours)


@dataclass(frozen=True)
class Asks:
    """What to ask GitHub for about a thread, so nothing no wanted kind needs costs anything."""

    pull_items: tuple[str, ...] = ()
    issue_items: tuple[str, ...] = ()
    ci: bool = False
    commits: bool = False


class _Resource[T](Node):
    resource: T | None = None


class SearchPage[T](Node):
    page_info: PageInfo
    nodes: list[T]


class Searched[T](Node):
    search: SearchPage[T]


def search_all[T](
    gh: GitHub, query: str, variables: dict[str, JsonValue], adapter: TypeAdapter[Searched[T]]
) -> list[T]:
    """Run a GraphQL search through every page of results."""
    found: list[T] = []
    after: str | None = None
    while True:
        page = gh.graphql(query, variables | {"after": after}, adapter).search
        found += page.nodes
        if not page.page_info.has_next_page:
            return found
        after = page.page_info.end_cursor


_PULL = TypeAdapter(_Resource[PullRequest])
_ISSUE = TypeAdapter(_Resource[Thread])


class _Page(Node):
    timeline_items: Timeline


_PAGE = TypeAdapter(_Resource[_Page])


def fetch_pull(gh: GitHub, url: str, since: datetime, viewer: str, asks: Asks) -> PullRequest | None:
    """Fetch a pull request with what's asked for on its timeline since a moment, or None if it's gone."""
    variables: dict[str, JsonValue] = {
        "url": url,
        "since": rfc3339(since),
        "viewer": viewer,
        "items": list(asks.pull_items),
        "timeline": bool(asks.pull_items),
        "ci": asks.ci,
        "commits": asks.commits,
    }
    pull = gh.graphql(PULL_QUERY, variables, _PULL).resource
    return _rest_of_timeline(gh, pull, PULL_PAGE_QUERY, variables)


def fetch_issue(gh: GitHub, url: str, since: datetime, asks: Asks) -> Thread | None:
    variables: dict[str, JsonValue] = {
        "url": url,
        "since": rfc3339(since),
        "items": list(asks.issue_items),
        "timeline": bool(asks.issue_items),
    }
    issue = gh.graphql(ISSUE_QUERY, variables, _ISSUE).resource
    return _rest_of_timeline(gh, issue, ISSUE_PAGE_QUERY, variables)


def _rest_of_timeline[T: Thread](gh: GitHub, thread: T | None, query: str, variables: dict[str, JsonValue]) -> T | None:
    """Fetch the pages of a thread's timeline after the first, and add their items to it."""
    if thread is None or thread.timeline_items is None:
        return thread
    paging = {key: variables[key] for key in ("url", "since", "items")}
    page = thread.timeline_items
    while page.page_info.has_next_page and page.page_info.end_cursor:
        more = gh.graphql(query, paging | {"after": page.page_info.end_cursor}, _PAGE).resource
        if more is None:
            break
        thread.timeline_items.nodes.extend(more.timeline_items.nodes)
        page = more.timeline_items
    return thread

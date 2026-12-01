from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from pydantic.alias_generators import to_camel

from github_slack_notifications.events import EventKind
from github_slack_notifications.github import GitHub, Notification, rfc3339
from github_slack_notifications.happening import Happening

TIMELINE_KINDS = {
    "ReopenedEvent": EventKind.REOPENED,
    "RenamedTitleEvent": EventKind.RENAMED,
    "ReadyForReviewEvent": EventKind.READY_FOR_REVIEW,
    "ConvertToDraftEvent": EventKind.CONVERTED_TO_DRAFT,
    "HeadRefForcePushedEvent": EventKind.FORCE_PUSHED,
    "BaseRefChangedEvent": EventKind.BASE_CHANGED,
    "ReviewDismissedEvent": EventKind.REVIEW_DISMISSED,
}

_ACTOR = "actor { __typename login }"
QUERY = f"""
query ThreadChanges($owner: String!, $name: String!, $number: Int!, $since: DateTime!) {{
  repository(owner: $owner, name: $name) {{
    issueOrPullRequest(number: $number) {{
      ... on Issue {{
        ...Edit
        comments(last: 30) {{ nodes {{ ...Edit }} }}
        timelineItems(since: $since, last: 20, itemTypes: [REOPENED_EVENT, RENAMED_TITLE_EVENT]) {{
          nodes {{ ...TimelineEvent }}
        }}
      }}
      ... on PullRequest {{
        ...Edit
        comments(last: 30) {{ nodes {{ ...Edit }} }}
        reviews(last: 20) {{ nodes {{ ...Edit comments(last: 30) {{ nodes {{ ...Edit }} }} }} }}
        timelineItems(
          since: $since
          last: 20
          itemTypes: [
            REOPENED_EVENT
            RENAMED_TITLE_EVENT
            READY_FOR_REVIEW_EVENT
            CONVERT_TO_DRAFT_EVENT
            HEAD_REF_FORCE_PUSHED_EVENT
            BASE_REF_CHANGED_EVENT
            REVIEW_DISMISSED_EVENT
          ]
        ) {{
          nodes {{ ...TimelineEvent }}
        }}
      }}
    }}
  }}
}}

fragment Edit on Comment {{
  lastEditedAt
  editor {{ __typename login }}
  ... on UniformResourceLocatable {{ url }}
  ... on IssueComment {{ url }}
  ... on PullRequestReview {{ url }}
  ... on PullRequestReviewComment {{ url }}
}}

fragment TimelineEvent on Node {{
  __typename
  {" ".join(f"... on {name} {{ createdAt {_ACTOR} }}" for name in TIMELINE_KINDS)}
}}
"""


class _Node(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, validate_by_name=True)


class _Actor(_Node):
    typename: str = Field(alias="__typename")
    login: str

    @property
    def rest_login(self) -> str:
        """The login as the REST API spells it, where apps carry a [bot] suffix."""
        return f"{self.login}[bot]" if self.typename == "Bot" else self.login


class _Editable(_Node):
    url: str = ""
    last_edited_at: datetime | None = None
    editor: _Actor | None = None


class _Comments(_Node):
    nodes: list[_Editable]


class _Review(_Editable):
    comments: _Comments


class _Reviews(_Node):
    nodes: list[_Review]


class _TimelineEvent(_Node):
    typename: str = Field(alias="__typename")
    created_at: datetime
    actor: _Actor | None = None


class _Timeline(_Node):
    nodes: list[_TimelineEvent]


class _Thread(_Editable):
    comments: _Comments
    reviews: _Reviews = Field(default_factory=lambda: _Reviews(nodes=[]))
    timeline_items: _Timeline


class _Repository(_Node):
    issue_or_pull_request: _Thread


class _Data(_Node):
    repository: _Repository


_DATA = TypeAdapter(_Data)


def fetch_changes(gh: GitHub, n: Notification, number: int, since: datetime) -> list[Happening]:
    owner, _, name = n.repository.full_name.partition("/")
    variables = {"owner": owner, "name": name, "number": number, "since": rfc3339(since)}
    thread = gh.graphql(QUERY, variables, _DATA).repository.issue_or_pull_request

    edits: list[tuple[_Editable, str]] = [(thread, "Description")]
    edits += [(c, "Comment") for c in thread.comments.nodes]
    for review in thread.reviews.nodes:
        edits += [(review, "Review"), *((c, "Review comment") for c in review.comments.nodes)]
    happenings = [
        Happening(EventKind.EDITED, e.last_edited_at, e.editor.rest_login if e.editor else "", e.url, what)
        for e, what in edits
        if e.last_edited_at is not None
    ]
    happenings += [
        Happening(TIMELINE_KINDS[t.typename], t.created_at, t.actor.rest_login if t.actor else "")
        for t in thread.timeline_items.nodes
        if t.typename in TIMELINE_KINDS
    ]
    return happenings

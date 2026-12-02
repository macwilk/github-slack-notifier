from dataclasses import dataclass
from itertools import batched
from typing import Annotated, Literal
lazy from collections.abc import Mapping
lazy from datetime import datetime

from pydantic import Field, JsonValue, TypeAdapter

from github_slack_notifications.events import Event, EventKind
from github_slack_notifications.state import Watch
from github_slack_notifications.threads import ACTOR, Actor, Located, Login, Node, Parent, name_of
from github_slack_notifications.updates import QUOTE_LENGTH, Rules, Viewer, by_someone_else, excerpt, people
lazy from github_slack_notifications.github import GitHub

PULLS_PER_QUERY = 20
NODES_PER_QUERY = 50
EMOJI = {
    "THUMBS_UP": ":+1:",
    "THUMBS_DOWN": ":-1:",
    "LAUGH": ":laughing:",
    "HOORAY": ":tada:",
    "CONFUSED": ":confused:",
    "HEART": ":heart:",
    "ROCKET": ":rocket:",
    "EYES": ":eyes:",
}

# Counting reactors without listing them costs next to nothing, so every look counts and only changes are fetched.
COUNTS = "id reactionGroups { content reactors { totalCount } }"

YOURS_QUERY = f"""
query YourReactions {{
  viewer {{
    issueComments(first: 40, orderBy: {{field: UPDATED_AT, direction: DESC}}) {{
      nodes {{ {COUNTS} }}
    }}
    pullRequests(first: 20, states: OPEN, orderBy: {{field: UPDATED_AT, direction: DESC}}) {{
      nodes {{ {COUNTS} }}
    }}
    issues(first: 20, states: OPEN, orderBy: {{field: UPDATED_AT, direction: DESC}}) {{
      nodes {{ {COUNTS} }}
    }}
  }}
}}
"""

THREAD_FLAGS = "reviewThreads(last: 50) { nodes { id isResolved } }"
YOUR_REVIEWS = f"""
  viewerReviews: reviews(author: $login, last: 10) {{
    nodes {{ {COUNTS} comments(last: 30) {{ nodes {{ {COUNTS} }} }} }}
  }}
"""

REACTIONS = """
  reactions(last: 20, orderBy: {field: CREATED_AT, direction: ASC}) { nodes { id content createdAt user { login } } }
"""
DETAILS_QUERY = f"""
query Details($ids: [ID!]!) {{
  nodes(ids: $ids) {{
    __typename
    ... on PullRequestReviewThread {{
      id isResolved resolvedBy {{ login }} path line originalLine
      pullRequest {{ ...Pull }}
      comments(first: 1) {{ nodes {{ url body author {{ ...Actor }} }} }}
    }}
    ... on IssueComment {{ id url body {REACTIONS} issue {{ ...Issue }} onPull: pullRequest {{ ...Pull }} }}
    ... on PullRequestReviewComment {{ id url body path line originalLine {REACTIONS} pullRequest {{ ...Pull }} }}
    ... on PullRequestReview {{ id url body {REACTIONS} pullRequest {{ ...Pull }} }}
    ... on PullRequest {{ id body {REACTIONS} ...Pull }}
    ... on Issue {{ id body {REACTIONS} ...Issue }}
  }}
}}
fragment Pull on PullRequest {{
  url number title headRefName baseRefName repository {{ nameWithOwner url }} author {{ ...Actor }}
}}
fragment Issue on Issue {{ url number title repository {{ nameWithOwner url }} author {{ ...Actor }} }}
{ACTOR}
"""


def watch_query(pulls: int, *, reactions: bool, resolves: bool) -> str:
    # GitHub refuses a query that declares a variable it doesn't use, and only your reviews need the login.
    params = ", ".join(["$login: String!"] * reactions + [f"$u{i}: URI!" for i in range(pulls)])
    asked = " ".join([THREAD_FLAGS] * resolves + [YOUR_REVIEWS] * reactions)
    fields = " ".join(f"p{i}: resource(url: $u{i}) {{ ... on PullRequest {{ {asked} }} }}" for i in range(pulls))
    return f"query Watch({params}) {{ {fields} }}"


class Reactors(Node):
    total_count: int


class Group(Node):
    content: str
    reactors: Reactors


class Counted(Node):
    id: str
    reaction_groups: list[Group] = Field(default_factory=list)

    @property
    def counts(self) -> dict[str, int]:
        return {g.content: g.reactors.total_count for g in self.reaction_groups if g.reactors.total_count}


class CountedList(Node):
    nodes: list[Counted]


class CountedReview(Counted):
    comments: CountedList


class CountedReviews(Node):
    nodes: list[CountedReview]


class ThreadFlag(Node):
    id: str
    is_resolved: bool


class ThreadFlags(Node):
    nodes: list[ThreadFlag]


class Watched(Node):
    review_threads: ThreadFlags = ThreadFlags(nodes=[])
    viewer_reviews: CountedReviews = CountedReviews(nodes=[])


class YoursViewer(Node):
    issue_comments: CountedList
    pull_requests: CountedList
    issues: CountedList


class Yours(Node):
    viewer: YoursViewer


_YOURS = TypeAdapter(Yours)
_WATCHED = TypeAdapter(dict[str, Watched | None])


def look(gh: GitHub, pulls: list[str], login: str, wanted: frozenset[EventKind]) -> Watch:
    """Take stock of review threads on the pull requests watched, and reactions on everything of yours.

    Only what the kinds wanted need is fetched: reactions, resolves, or both.
    """
    reactions = EventKind.REACTED in wanted
    resolves = bool(wanted & {EventKind.RESOLVED, EventKind.UNRESOLVED})
    counted: list[Counted] = []
    if reactions:
        viewer = gh.graphql(YOURS_QUERY, {}, _YOURS).viewer
        counted += [*viewer.issue_comments.nodes, *viewer.pull_requests.nodes, *viewer.issues.nodes]
    resolved: dict[str, bool] = {}
    for chunk in batched(pulls, PULLS_PER_QUERY, strict=False) if reactions or resolves else ():
        query = watch_query(len(chunk), reactions=reactions, resolves=resolves)
        variables: dict[str, JsonValue] = {f"u{i}": url for i, url in enumerate(chunk)}
        if reactions:
            variables["login"] = login
        for watched in gh.graphql(query, variables, _WATCHED).values():
            if watched is None:
                continue
            resolved |= {t.id: t.is_resolved for t in watched.review_threads.nodes}
            for review in watched.viewer_reviews.nodes:
                counted += [review, *review.comments.nodes]
    return Watch(resolved=resolved, reactions={c.id: c.counts for c in counted})


@dataclass(frozen=True)
class Changes:
    # Review threads resolved or unresolved since the last look.
    flipped: list[str]
    # Things of yours to how many more of each reaction they have.
    gained: dict[str, dict[str, int]]

    @property
    def ids(self) -> list[str]:
        return [*self.flipped, *self.gained]


def changed(before: Watch, now: Watch, *, unseen_count: bool = False) -> Changes:
    """Pick out the threads resolved or unresolved since the last look, and what gained a reaction.

    Something not there last time counts only with unseen_count, for looking back over a stretch with no last look.
    """
    flipped = [i for i, resolved in now.resolved.items() if before.resolved.get(i, resolved) != resolved]
    gained: dict[str, dict[str, int]] = {}
    for i, counts in now.reactions.items():
        if i not in before.reactions and not unseen_count:
            continue
        had = before.reactions.get(i, {})
        if more := {content: n - had.get(content, 0) for content, n in counts.items() if n > had.get(content, 0)}:
            gained[i] = more
    return Changes(flipped=flipped, gained=gained)


class Reaction(Node):
    id: str
    content: str
    created_at: datetime
    user: Login | None = None


class Reactions(Node):
    nodes: list[Reaction]


class FirstComment(Node):
    url: str
    body: str = ""
    author: Actor | None = None


class FirstComments(Node):
    nodes: list[FirstComment]


class FlippedThread(Located):
    typename: Literal["PullRequestReviewThread"] = Field(alias="__typename")
    id: str
    is_resolved: bool
    resolved_by: Login | None = None
    pull_request: Parent
    comments: FirstComments


class ReactedComment(Node):
    typename: Literal["IssueComment"] = Field(alias="__typename")
    id: str
    url: str
    body: str = ""
    reactions: Reactions
    issue: Parent | None = None
    on_pull: Parent | None = None


class ReactedReviewComment(Located):
    typename: Literal["PullRequestReviewComment"] = Field(alias="__typename")
    id: str
    url: str
    body: str = ""
    reactions: Reactions
    pull_request: Parent


class ReactedReview(Node):
    typename: Literal["PullRequestReview"] = Field(alias="__typename")
    id: str
    url: str
    body: str = ""
    reactions: Reactions
    pull_request: Parent


class ReactedThread(Parent):
    """A pull request or issue reacted to in its description."""

    typename: Literal["PullRequest", "Issue"] = Field(alias="__typename")
    id: str
    body: str = ""
    reactions: Reactions


type Detail = Annotated[
    FlippedThread | ReactedComment | ReactedReviewComment | ReactedReview | ReactedThread,
    Field(discriminator="typename"),
]
type Reacted = ReactedComment | ReactedReviewComment | ReactedReview | ReactedThread


class _Details(Node):
    nodes: list[Detail | None]


_DETAILS = TypeAdapter(_Details)


def details(gh: GitHub, ids: list[str]) -> list[Detail]:
    found: list[Detail] = []
    for chunk in batched(ids, NODES_PER_QUERY, strict=False):
        found += [d for d in gh.graphql(DETAILS_QUERY, {"ids": list(chunk)}, _DETAILS).nodes if d is not None]
    return found


@dataclass(frozen=True)
class Lens:
    """What a look judges news by: whose it is, what's muted, and how much each reaction count grew."""

    viewer: Viewer
    rules: Rules
    gained: Mapping[str, dict[str, int]]
    now: datetime
    # Only when looking back over a stretch with no last look: reactions from before it are old.
    since: datetime | None = None

    def news(self, found: list[Detail]) -> list[Event]:
        """Turn what changed into events."""
        events = [self._flip(thing) if isinstance(thing, FlippedThread) else self._reactions(thing) for thing in found]
        return [event for event in events if event is not None]

    def _flip(self, thread: FlippedThread) -> Event | None:
        """Tell you about a review thread on your pull request resolved or unresolved, or yours resolved elsewhere.

        GitHub doesn't keep who unresolved a thread, so that's only told on your own pull requests.
        """
        first = thread.comments.nodes[0] if thread.comments.nodes else None
        starter = name_of(first.author if first else None)
        yours = self.viewer.is_me(name_of(thread.pull_request.author))
        started_it = self.viewer.is_me(starter)
        common: dict[str, object] = {
            "id": f"{'resolved' if thread.is_resolved else 'unresolved'}:{thread.id}:{self.now.isoformat()}",
            "at": self.now,
            "url": first.url if first else thread.pull_request.url,
            "location": thread.location,
            "excerpt": excerpt(first.body, QUOTE_LENGTH) if first else "",
            **thread.pull_request.about(),
        }
        if thread.is_resolved:
            resolver = thread.resolved_by.login if thread.resolved_by else ""
            if not resolver or not by_someone_else(resolver, self.viewer, self.rules):
                return None
            if not (yours or started_it):
                return None
            if started_it:
                target = "your comment"
            elif starter == resolver:
                target = "their comment"
            else:
                target = f"a comment from {people([starter])}"
            return Event.model_validate(common | {"kind": EventKind.RESOLVED, "actor": resolver, "target": target})
        if not yours:
            return None
        target = "Your comment" if started_it else f"A comment from {people([starter])}"
        return Event.model_validate(common | {"kind": EventKind.UNRESOLVED, "target": target})

    def _counts(self, reaction: Reaction) -> bool:
        login = reaction.user.login if reaction.user else ""
        return (
            bool(login)
            and (self.since is None or reaction.created_at > self.since)
            and by_someone_else(login, self.viewer, self.rules)
            and not (self.rules.app_reactions_muted and login.endswith("[bot]"))
        )

    def _reactions(self, thing: Reacted) -> Event | None:
        """Gather the reactions others made to one of your things as one event.

        A count that grew by n means the newest n reactions of that kind are new.
        """
        gained = self.gained.get(thing.id, {})
        newest = [
            r for content, n in gained.items() for r in [r for r in thing.reactions.nodes if r.content == content][-n:]
        ]
        new = sorted((r for r in newest if self._counts(r)), key=lambda r: r.created_at)
        noun, parent, location = _noun_and_parent(thing)
        if not new or parent is None:
            return None
        return Event.model_validate(
            {
                "id": "reacted:" + ",".join(r.id for r in new),
                "kind": EventKind.REACTED,
                "at": max(r.created_at for r in new),
                "actor": people([r.user.login for r in new if r.user]),
                "detail": " ".join(dict.fromkeys(EMOJI.get(r.content, f":{r.content.lower()}:") for r in new)),
                "target": f"your {noun}",
                "location": location,
                "excerpt": excerpt(thing.body, QUOTE_LENGTH),
                "url": thing.url,
                **parent.about(),
            }
        )


def _noun_and_parent(thing: Reacted) -> tuple[str, Parent | None, str]:
    """Say what was reacted to, the pull request or issue it's on, and where in the diff."""
    match thing:
        case ReactedComment():
            return "comment", thing.on_pull or thing.issue, ""
        case ReactedReviewComment():
            return "comment", thing.pull_request, thing.location
        case ReactedReview():
            return "review", thing.pull_request, ""
        case ReactedThread():
            return ("pull request" if thing.typename == "PullRequest" else "issue"), thing, ""

import json
lazy from datetime import datetime

from pydantic import TypeAdapter
lazy import httpx2

from github_slack_notifications.events import EventKind
from github_slack_notifications.state import Watch
from github_slack_notifications.updates import Rules, Viewer
from github_slack_notifications.watch import PULLS_PER_QUERY, Detail, FlippedThread, Lens, changed, details, look
from tests.support import NOON, PULL, counts, fake_github, minutes, my_comment, parent, reaction, respond, review_thread

K = EventKind
ME = Viewer(login="me")
RULES = Rules(is_muted_author=lambda login: login == "vercel[bot]", ignored_checks=frozenset)
SINCE = NOON - minutes(5)
_DETAIL = TypeAdapter(Detail)


def lens(
    gained: dict[str, dict[str, int]],
    rules: Rules = RULES,
    since: datetime | None = None,
) -> Lens:
    return Lens(ME, rules, gained, NOON, since=since)


def news(*things: dict[str, object], rules: Rules = RULES, gained: dict[str, dict[str, int]] | None = None) -> list:
    """Judge things that changed, each having gained one of every reaction kind it has unless gained says otherwise."""
    parsed = [_DETAIL.validate_python(t) for t in things]
    every = {d.id: {r.content: 1 for r in d.reactions.nodes} for d in parsed if not isinstance(d, FlippedThread)}
    return lens(gained if gained is not None else every, rules).news(parsed)


class TestChanged:
    def test_threads_that_flipped_and_things_that_gained_a_reaction(self) -> None:
        before = Watch(
            resolved={"t1": False, "t2": True, "t3": False},
            reactions={"c1": {"THUMBS_UP": 1}, "c2": {"HEART": 2}, "c3": {}},
        )
        now = Watch(
            resolved={"t1": True, "t2": False, "t3": False, "t4": True},
            reactions={"c1": {"THUMBS_UP": 1, "HEART": 1}, "c2": {"HEART": 1}, "c3": {}, "c4": {"EYES": 1}},
        )
        changes = changed(before, now)
        assert changes.flipped == ["t1", "t2"]
        assert changes.gained == {"c1": {"HEART": 1}}, "new threads and things are taken stock of, not told"

    def test_looking_back_takes_in_everything_with_reactions(self) -> None:
        now = Watch(resolved={"t1": True}, reactions={"c1": {"EYES": 1}, "c2": {}})
        assert changed(Watch(), now, unseen_count=True).ids == ["c1"]


def test_a_look_counts_your_things_and_the_watched_pull_requests_threads() -> None:
    asked: list[int] = []

    def watch(request: httpx2.Request) -> httpx2.Response:
        variables = json.loads(request.content)["variables"]
        pulls = sorted(k for k in variables if k.startswith("u"))
        asked.append(len(pulls))
        review = counts("r1", [reaction("x1", "kim")]) | {"comments": {"nodes": [counts("rc1", [])]}}
        watched = {"reviewThreads": {"nodes": [{"id": "t1", "isResolved": True}]}, "viewerReviews": {"nodes": [review]}}
        return respond({"data": {f"p{i}": watched if i == 0 else None for i in range(len(pulls))}})

    viewer = {
        "issueComments": {"nodes": [counts("c1", [reaction("x2", "kim"), reaction("x3", "lee", "HEART")])]},
        "pullRequests": {"nodes": [counts("pr1", [])]},
        "issues": {"nodes": []},
    }
    gh = fake_github({"graphql:YourReactions": {"data": {"viewer": viewer}}, "graphql:Watch": watch})
    pulls = [f"https://github.com/acme/app/pull/{n}" for n in range(PULLS_PER_QUERY + 1)]
    seen = look(gh, pulls, "me", frozenset({K.REACTED, K.RESOLVED}))
    assert asked == [PULLS_PER_QUERY, 1]
    assert seen.resolved == {"t1": True}
    assert seen.reactions == {
        "c1": {"THUMBS_UP": 1, "HEART": 1},
        "pr1": {},
        "r1": {"THUMBS_UP": 1},
        "rc1": {},
    }


def test_a_look_fetches_only_what_the_kinds_wanted_need() -> None:
    queries: list[str] = []

    def watch(request: httpx2.Request) -> httpx2.Response:
        queries.append(json.loads(request.content)["query"])
        return respond({"data": {"p0": {"reviewThreads": {"nodes": [{"id": "t1", "isResolved": False}]}}}})

    gh = fake_github({"graphql:Watch": watch})
    seen = look(gh, [PULL], "me", frozenset({K.UNRESOLVED}))
    assert seen.resolved == {"t1": False}
    assert "viewerReviews" not in queries[0], "reactions aren't wanted, so neither are your reviews' counts"
    assert "$login" not in queries[0], "GitHub refuses a query declaring a variable it doesn't use"
    assert look(fake_github({}), [PULL], "me", frozenset()) == Watch()


def test_details_skip_what_has_gone() -> None:
    gh = fake_github({"graphql:Details": {"data": {"nodes": [None, review_thread("t1", "kim", resolved_by="lee")]}}})
    assert [d.id for d in details(gh, ["gone", "t1"])] == ["t1"]


class TestResolves:
    def test_on_your_pull_request(self) -> None:
        events = news(
            review_thread("t1", "greptile-apps[bot]", resolved_by="greptile-apps[bot]"),
            review_thread("t2", "greptile-apps[bot]", resolved_by="kim"),
            review_thread("t3", "kim", resolved_by="me"),
            review_thread("t4", "kim", resolved_by="vercel[bot]"),
        )
        assert [(e.kind, e.actor, e.target, e.location) for e in events] == [
            (K.RESOLVED, "greptile-apps[bot]", "their comment", "widget.py:3"),
            (K.RESOLVED, "kim", "a comment from greptile-apps[bot]", "widget.py:3"),
        ]
        assert (events[0].url, events[0].excerpt, events[0].subject.text) == (
            f"{PULL}#discussion_t1",
            "Rename this",
            "#7 Add the widget",
        )

    def test_on_others_pull_requests_only_your_threads(self) -> None:
        theirs = parent(author="kim")
        events = news(
            review_thread("t1", "me", resolved_by="kim", pullRequest=theirs),
            review_thread("t2", "lee", resolved_by="kim", pullRequest=theirs),
            review_thread("t3", "me", pullRequest=theirs),
        )
        assert [(e.kind, e.target) for e in events] == [(K.RESOLVED, "your comment")]

    def test_unresolved_on_your_pull_request_without_saying_who(self) -> None:
        events = news(review_thread("t1", "greptile-apps[bot]"), review_thread("t2", "me"))
        assert [(e.kind, e.actor, e.target) for e in events] == [
            (K.UNRESOLVED, "", "a comment from greptile-apps[bot]"),
            (K.UNRESOLVED, "", "your comment"),
        ]


class TestReactions:
    def test_what_each_count_gained_from_others_in_one_post(self) -> None:
        comment = my_comment(
            "c1",
            [
                reaction("before", "sam"),
                reaction("x1", "kim"),
                reaction("mine", "me"),
                reaction("x2", "lee", "HEART"),
                reaction("x3", "kim", "HEART"),
                reaction("app", "greptile-apps[bot]"),
            ],
        )
        gained = {"c1": {"THUMBS_UP": 3, "HEART": 2}}
        events = lens(gained).news([_DETAIL.validate_python(comment)])
        assert [(e.kind, e.actor, e.detail, e.target, e.excerpt, e.url) for e in events] == [
            (K.REACTED, "kim and lee", ":+1: :heart:", "your comment", "Shipping this today", f"{PULL}#issuecomment-c1")
        ]

    def test_looking_back_leaves_out_reactions_from_before(self) -> None:
        reactions = [reaction("old", "sam", at=SINCE - minutes(1)), reaction("x1", "lee")]
        comment = _DETAIL.validate_python(my_comment("c1", reactions))
        assert [e.actor for e in lens({"c1": {"THUMBS_UP": 2}}, since=SINCE).news([comment])] == ["lee"]

    def test_app_reactions_when_unmuted(self) -> None:
        unmuted = Rules(RULES.is_muted_author, RULES.ignored_checks, app_reactions_muted=False)
        events = news(my_comment("c1", [reaction("app", "greptile-apps[bot]")]), rules=unmuted)
        assert [e.actor for e in events] == ["greptile-apps[bot]"]

    def test_nothing_new_says_nothing(self) -> None:
        assert news(my_comment("c1", [reaction("app", "greptile-apps[bot]"), reaction("mine", "me")])) == []

    def test_what_was_reacted_to(self) -> None:
        reacted = [reaction("x1", "kim")]
        review_comment: dict[str, object] = {
            "__typename": "PullRequestReviewComment",
            "id": "rc1",
            "url": f"{PULL}#discussion_rrc1",
            "body": "Nit",
            "path": "widget.py",
            "line": None,
            "originalLine": 9,
            "reactions": {"nodes": reacted},
            "pullRequest": parent(),
        }
        review: dict[str, object] = {
            "__typename": "PullRequestReview",
            "id": "r1",
            "url": f"{PULL}#pullrequestreview-r1",
            "body": "",
            "reactions": {"nodes": reacted},
            "pullRequest": parent(),
        }
        described = parent() | {
            "__typename": "PullRequest",
            "id": "p1",
            "body": "Adds it",
            "reactions": {"nodes": reacted},
        }
        issue = my_comment("c2", reacted, onPull=None, issue=parent() | {"url": "https://github.com/acme/app/issues/7"})
        events = news(review_comment, review, described, issue)
        assert [(e.target, e.location, e.subject.url) for e in events] == [
            ("your comment", "widget.py:9", PULL),
            ("your review", "", PULL),
            ("your pull request", "", PULL),
            ("your comment", "", "https://github.com/acme/app/issues/7"),
        ]

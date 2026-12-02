import json
import threading
from typing import Any
lazy from collections.abc import Callable
lazy from datetime import datetime
lazy from pathlib import Path

import httpx2
import pytest
from pydantic import SecretStr

from github_slack_notifications.engine import ALERT_AFTER, PROBE_EVERY, Connections, Engine
from github_slack_notifications.events import EventKind
from github_slack_notifications.github import GitHub, GitHubUnavailableError
from github_slack_notifications.settings import Digest, Mute, SlackSettings
from github_slack_notifications.state import State
from tests.support import (
    NOON,
    PULL,
    actor,
    check,
    comment,
    counts,
    fake_slack,
    found_pull,
    happened,
    minutes,
    my_comment,
    no_sleep,
    notification,
    operation_of,
    page,
    pull,
    reaction,
    respond,
    review,
    review_thread,
    settings,
    waiting,
)

# Everything but the digest, running CI and description edits, which the tests ask for when they want them.
POSTED = [k for k in EventKind if k not in {EventKind.REVIEW_DIGEST, EventKind.CI_RUNNING, EventKind.EDITED}]


class World:
    """GitHub and Slack as the engine sees them, with a clock and switches for outages."""

    def __init__(self) -> None:
        self.now = NOON
        self.pull: dict[str, Any] = pull(items=[comment("old", "kim", "From before you started")])
        self.inbox: list[dict[str, object]] = []
        self.github_down = False
        self.slack_down = False
        self.slack_refuses: str = ""
        self.posts: list[dict[str, object]] = []
        self.edits: list[dict[str, Any]] = []
        # Each GraphQL operation asked, with its variables.
        self.asked: list[tuple[str, dict[str, Any]]] = []
        self.paths: list[str] = []
        # Whether discovery's searches return the pull request at all.
        self.discoverable = True
        self.marked_read: list[str] = []
        self.waiting: list[dict[str, object]] = []
        # Review threads on the pull request, and comments of yours elsewhere, as GitHub details them.
        self.review_threads: dict[str, dict[str, Any]] = {}
        self.my_comments: dict[str, dict[str, Any]] = {}

    def clock(self) -> datetime:
        return self.now

    def advance(self, by_minutes: float) -> None:
        self.now += minutes(by_minutes)

    def add_comment(self, node_id: str, login: str, body: str) -> None:
        self.add(comment(node_id, login, body, at=self.now))

    def add(self, item: dict[str, object]) -> None:
        self.pull["timelineItems"]["nodes"].append(item)
        self.pull["updatedAt"] = self.now.isoformat()

    def github(self, request: httpx2.Request) -> httpx2.Response:
        if self.github_down:
            return httpx2.Response(502, content=b"<html>unicorn</html>")
        path = request.url.path
        self.paths.append(path)
        if path == "/graphql":
            return respond({"data": self._graphql(json.loads(request.content))})
        routes = {
            "/user": {"login": "me"},
            "/rate_limit": {"resources": {}},
            "/notifications": self.inbox,
        }
        if request.method == "PATCH":
            self.marked_read.append(path.rsplit("/", 1)[1])
            return httpx2.Response(205)
        if path not in routes:
            pytest.fail(f"unexpected {request.method} {request.url}")
        return respond(routes[path])

    def _graphql(self, body: dict[str, Any]) -> object:
        query = str(body["query"])
        operation = operation_of(query)
        self.asked.append((operation, body.get("variables") or {}))
        answers: dict[str, Callable[[dict[str, Any]], object]] = {
            "Teams": lambda _: {
                "viewer": {"organizations": {"nodes": [{"teams": {"nodes": [{"combinedSlug": "acme/platform"}]}}]}}
            },
            "SyncPullRequest": lambda _: {"resource": self.pull},
            "WaitingOnYou": lambda _: {"search": page(self.waiting)},
            "Discover": self._discover,
            "YourReactions": lambda _: {
                "viewer": {
                    "issueComments": {
                        "nodes": [counts(c["id"], c["reactions"]["nodes"]) for c in self.my_comments.values()]
                    },
                    "pullRequests": {"nodes": []},
                    "issues": {"nodes": []},
                }
            },
            "Watch": lambda _: {
                "p0": {
                    "reviewThreads": {
                        "nodes": [{"id": t["id"], "isResolved": t["isResolved"]} for t in self.review_threads.values()]
                    },
                    "viewerReviews": {"nodes": []},
                }
            },
            "Details": lambda b: {
                "nodes": [(self.review_threads | self.my_comments).get(i) for i in b["variables"]["ids"]]
            },
        }
        if operation not in answers:
            pytest.fail(f"unexpected query {query[:60]}")
        return answers[operation](body)

    def _discover(self, body: dict[str, Any]) -> object:
        mine = "author:@me" in str(body["variables"])
        found = {key: self.pull[key] for key in ("url", "updatedAt", "state", "headRefOid", "mergeable")}
        rollup = self.pull["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["state"]
        return {"search": page([found_pull(rollup, **found)] if mine and self.discoverable else [])}

    def slack(self, request: httpx2.Request) -> httpx2.Response:
        if self.slack_down:
            return respond({"ok": False, "error": "service_unavailable"})
        message = json.loads(request.content)
        if self.slack_refuses and (
            self.slack_refuses in json.dumps(message) and message.get("thread_ts") in {None, self.slack_refuses}
        ):
            error = "thread_not_found" if message.get("thread_ts") == self.slack_refuses else "msg_too_long"
            self.slack_refuses = ""
            return respond({"ok": False, "error": error})
        if request.url.path.endswith("/chat.update"):
            self.edits.append(message)
            return respond({"ok": True})
        self.posts.append(message)
        return respond({"ok": True, "channel": "D1", "ts": f"{len(self.posts)}.0"})


@pytest.fixture
def world() -> World:
    return World()


def engine(world: World, tmp_path: Path, *, dry_run: bool = False, **overrides: object) -> Engine:
    defaults: dict[str, object] = {
        "github_token": SecretStr("gho_test"),
        "slack_token": SecretStr("xoxb-test"),
        "notify": POSTED,
        "mute": Mute(),
        "mark_read": True,
        "push": False,
        "sync_interval": 60,
        "ignore_checks": {},
        "state_file": tmp_path / "state.json",
        "slack": SlackSettings(channel="U123", threads=True),
        "digest": Digest(),
    }
    configured = settings(**defaults | overrides)
    github = GitHub("gho_test", transport=httpx2.MockTransport(world.github), sleep=no_sleep)
    connections = Connections(github=github, slack=fake_slack(world.slack), clock=world.clock)
    return Engine(configured, connections, dry_run=dry_run)


def shown(post: dict[str, object]) -> str:
    """Read what a notification says: an event's fallback, or a plain message's text."""
    match post:
        case {"attachments": [{"fallback": str(fallback)}, *_]}:
            return fallback
        case {"text": str(text)}:
            return text
    msg = f"no text in {post}"
    raise AssertionError(msg)


def texts(world: World) -> list[str]:
    return [shown(post) for post in world.posts]


def test_the_first_run_records_what_exists_without_posting_it(world: World, tmp_path: Path) -> None:
    e = engine(world, tmp_path)
    e.cycle()
    e.deliver()
    assert world.posts == []
    state = State.load(tmp_path / "state.json")
    assert state.bootstrapped
    assert PULL in state.threads


def test_posts_each_new_thing_once_flat_by_default(world: World, tmp_path: Path) -> None:
    e = engine(world, tmp_path, slack=SlackSettings(channel="U123"))
    e.cycle()
    for node_id in ("c1", "c2"):
        world.advance(1)
        world.add_comment(node_id, "kim", "hello")
        e.cycle()
        e.deliver()
    assert len(world.posts) == 2
    assert not any("thread_ts" in post for post in world.posts)


def test_posts_each_new_thing_once_in_the_pull_requests_thread(world: World, tmp_path: Path) -> None:
    e = engine(world, tmp_path)
    e.cycle()

    world.advance(1)
    world.add_comment("c1", "kim", "Can you rename this?")
    e.cycle()
    e.deliver()
    world.advance(1)
    e.cycle()
    e.deliver()
    assert texts(world) == [":speech_balloon: kim commented · #7 Add the widget"]
    assert "thread_ts" not in world.posts[0]

    world.advance(1)
    world.add_comment("c2", "greptile-apps[bot]", "P1 this breaks")
    e.cycle()
    e.deliver()
    assert (world.posts[1]["thread_ts"], world.posts[1]["reply_broadcast"]) == ("1.0", True)
    assert State.load(tmp_path / "state.json").threads[PULL].slack_ts == "1.0"


def test_muted_authors_and_your_own_activity_stay_quiet(world: World, tmp_path: Path) -> None:
    e = engine(world, tmp_path, mute=Mute(authors=["vercel[bot]"]))
    e.cycle()
    world.advance(1)
    world.add_comment("c1", "vercel[bot]", "Preview ready")
    world.add_comment("c2", "me", "Thanks")
    e.cycle()
    e.deliver()
    assert world.posts == []


FAILING = {
    "state": "FAILURE",
    "contexts": {
        "nodes": [check("build", "SUCCESS"), {"__typename": "StatusContext", "context": "Vercel", "state": "FAILURE"}]
    },
}


def test_a_new_pull_requests_failed_workflow_is_posted_once(world: World, tmp_path: Path) -> None:
    world.discoverable = False
    e = engine(world, tmp_path)
    e.cycle()
    world.advance(1)
    world.discoverable = True
    world.pull["commits"]["nodes"][0]["commit"]["statusCheckRollup"] = FAILING
    world.inbox = [notification("n1", "CheckSuite", "CI workflow run failed for add-widget branch")]
    e.cycle()
    e.deliver()
    failures = [text for text in texts(world) if "CI failed" in text]
    assert failures == [":red_circle: CI failed · #7 Add the widget"], "the card covers it, not the inbox too"


def test_ci_results_including_commit_statuses(world: World, tmp_path: Path) -> None:
    e = engine(world, tmp_path)
    e.cycle()
    world.advance(1)
    world.pull["commits"]["nodes"][0]["commit"]["statusCheckRollup"] = FAILING
    e.cycle()
    e.deliver()
    assert texts(world) == [":red_circle: CI failed · #7 Add the widget"]


def test_a_push_syncs_right_away(world: World, tmp_path: Path) -> None:
    e = engine(world, tmp_path)
    e.cycle()
    world.advance(0.2)
    approved = review("r1", "kim", "APPROVED") | {
        "createdAt": world.now.isoformat(),
        "submittedAt": world.now.isoformat(),
    }
    world.pull["timelineItems"]["nodes"].append(approved)
    e.sync_pushed({PULL, "https://github.com/acme/app/pull/999"})
    e.deliver()
    assert texts(world) == [":white_check_mark: kim approved · #7 Add the widget"]


def test_a_withdrawn_review_request_is_struck_out_even_after_a_restart(world: World, tmp_path: Path) -> None:
    me = actor("me")
    engine(world, tmp_path).cycle()
    world.advance(1)
    world.add(happened("ReviewRequestedEvent", "rr1", "kim", at=world.now, requestedReviewer=me))
    e = engine(world, tmp_path)
    e.cycle()
    e.deliver()
    assert texts(world) == [":eyes: kim requested your review · #7 Add the widget"]

    world.advance(1)
    world.add(happened("ReviewRequestRemovedEvent", "rr2", "kim", at=world.now, requestedReviewer=me))
    e = engine(world, tmp_path)
    e.cycle()
    e.deliver()
    assert len(world.posts) == 1, "taking it back edits the post instead of adding one"
    [edit] = world.edits
    attachment = edit["attachments"][0]
    assert (edit["channel"], edit["ts"], attachment["color"]) == ("D1", "1.0", "#6e7781")
    assert attachment["blocks"][1]["text"]["text"] == "~:eyes: *kim* requested your review~"

    world.advance(1)
    world.add(happened("ReviewRequestRemovedEvent", "rr3", "kim", at=world.now, requestedReviewer=me))
    e.cycle()
    e.deliver()
    assert len(world.edits) == 1, "a post is struck out once"


def test_withdrawing_one_request_leaves_the_other_alone(world: World, tmp_path: Path) -> None:
    e = engine(world, tmp_path)
    e.cycle()
    world.advance(1)
    me = actor("me")
    team = {"__typename": "Team", "combinedSlug": "acme/platform"}
    world.add(happened("ReviewRequestedEvent", "rr1", "kim", at=world.now, requestedReviewer=me))
    world.add(happened("ReviewRequestedEvent", "rr2", "kim", at=world.now, requestedReviewer=team))
    e.cycle()
    e.deliver()
    world.advance(1)
    world.add(happened("ReviewRequestRemovedEvent", "rr3", "kim", at=world.now, requestedReviewer=me))
    e.cycle()
    e.deliver()
    assert texts(world) == [
        ":eyes: kim requested your review · #7 Add the widget",
        ":eyes: kim requested a review from acme/platform · #7 Add the widget",
    ]
    assert [edit["ts"] for edit in world.edits] == ["1.0"], "only your own request's post is struck out"


def test_muted_repos_are_never_posted(world: World, tmp_path: Path) -> None:
    e = engine(world, tmp_path, mute=Mute(repos=["Acme/App"]))
    e.cycle()
    world.advance(1)
    world.add_comment("c1", "kim", "In a muted repo")
    e.cycle()
    e.deliver()
    assert world.posts == []


def test_reactions_and_resolves_are_told_once(world: World, tmp_path: Path) -> None:
    world.review_threads["t1"] = review_thread("t1", "greptile-apps[bot]")
    world.my_comments["c1"] = my_comment("c1", [reaction("x0", "kim", at=world.now)])
    e = engine(world, tmp_path)
    e.cycle()
    e.deliver()
    assert world.posts == [], "the first look takes stock"

    world.advance(1)
    world.review_threads["t1"] = review_thread("t1", "greptile-apps[bot]", resolved_by="greptile-apps[bot]")
    world.my_comments["c1"] = my_comment("c1", [reaction("x0", "kim"), reaction("x1", "lee", "HEART", at=world.now)])
    e.cycle()
    e.deliver()
    world.advance(1)
    e.cycle()
    e.deliver()
    assert texts(world) == [
        ":ballot_box_with_check: greptile-apps resolved their comment widget.py:3 · #7 Add the widget",
        ":heart: lee reacted to your comment · #7 Add the widget",
    ]


def test_nothing_wanted_reads_no_threads(world: World, tmp_path: Path) -> None:
    e = engine(world, tmp_path, notify=[])
    e.cycle()
    world.advance(1)
    world.add_comment("c1", "kim", "Unwanted")
    e.cycle()
    e.deliver()
    assert world.posts == []
    assert {operation for operation, _ in world.asked} == {"Teams"}


def syncs(world: World) -> list[dict[str, Any]]:
    return [variables for operation, variables in world.asked if operation == "SyncPullRequest"]


def test_the_first_run_leaves_closed_threads_unfetched(world: World, tmp_path: Path) -> None:
    world.pull["state"] = "MERGED"
    engine(world, tmp_path).cycle()
    assert syncs(world) == []


def test_the_refresh_leaves_what_discovery_found_unchanged_alone(world: World, tmp_path: Path) -> None:
    e = engine(world, tmp_path)
    e.cycle()
    world.advance(31)
    e.cycle()
    assert len(syncs(world)) == 1, "found and unchanged, so not fetched again"
    world.discoverable = False
    world.advance(31)
    e.cycle()
    assert len(syncs(world)) == 2, "no longer found, so refreshed now and then"


def test_ci_is_asked_for_only_on_your_own_pull_requests(world: World, tmp_path: Path) -> None:
    world.pull["author"] = actor("kim")
    e = engine(world, tmp_path, notify=[EventKind.CI_FAILED, EventKind.COMMENT])
    e.cycle()
    world.advance(1)
    world.add_comment("c1", "kim", "Another change")
    e.cycle()
    assert [v["ci"] for v in syncs(world)] == [True, False], "a thread seen first could be yours, then only yours are"


def test_a_pull_request_synced_by_push_isnt_fetched_again_by_the_next_cycle(world: World, tmp_path: Path) -> None:
    e = engine(world, tmp_path)
    e.cycle()
    world.advance(0.2)
    world.add_comment("c1", "kim", "Pushed")
    e.sync_pushed({PULL})
    fetched = len(syncs(world))
    e.cycle()
    assert len(syncs(world)) == fetched


def test_due_threads_are_fetched_side_by_side(world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    e = engine(world, tmp_path)
    together = threading.Barrier(2, timeout=5)

    def fetch(url: str, *_: object) -> str:
        together.wait()
        return url

    monkeypatch.setattr(e, "_fetch", fetch)
    assert e._fetch_all({"b", "a"}, NOON, NOON) == [("a", "a"), ("b", "b")], "one at a time would time out"


def test_push_stays_off_without_a_kind_it_speeds_up(world: World, tmp_path: Path) -> None:
    e = engine(world, tmp_path, notify=[EventKind.COMMENT], push=True)
    e.cycle()
    e.cycle()
    assert e._watched_pulls() == {PULL}
    assert "/event-subscriptions" not in world.paths


def test_only_what_the_kinds_wanted_need_is_fetched(world: World, tmp_path: Path) -> None:
    e = engine(world, tmp_path, notify=[EventKind.COMMENT])
    e.cycle()
    world.advance(1)
    world.add_comment("c1", "kim", "Wanted")
    world.add(happened("MergedEvent", "m1", "kim", at=world.now))
    e.cycle()
    e.deliver()
    assert texts(world) == [":speech_balloon: kim commented · #7 Add the widget"]
    assert {(tuple(v["items"]), v["timeline"], v["ci"], v["commits"]) for v in syncs(world)} == {
        (("ISSUE_COMMENT",), True, False, False)
    }
    assert not {"YourReactions", "Watch", "WaitingOnYou"} & {operation for operation, _ in world.asked}


class TestGitHubOutages:
    def test_a_cycle_reports_github_down(self, world: World, tmp_path: Path) -> None:
        e = engine(world, tmp_path)
        world.github_down = True
        with pytest.raises(GitHubUnavailableError):
            e.cycle()

    def test_probes_until_github_answers_then_catches_up(self, world: World, tmp_path: Path) -> None:
        e = engine(world, tmp_path)
        e.cycle()
        world.github_down = True
        world.advance(1)
        world.add_comment("c1", "kim", "Written during the outage")
        with pytest.raises(GitHubUnavailableError) as raised:
            e.cycle()
        e._github_failing(raised.value)

        assert e._attempt_cycle() == PROBE_EVERY, "it only probes while GitHub is down"
        world.github_down = False
        assert e._attempt_cycle() == 60.0
        e.deliver()
        assert e.failing_since is None
        assert texts(world) == [":speech_balloon: kim commented · #7 Add the widget"]

    def test_alerts_once_after_a_long_outage_and_again_on_recovery(self, world: World, tmp_path: Path) -> None:
        e = engine(world, tmp_path)
        e.cycle()
        down = GitHubUnavailableError("502 Bad Gateway")
        e._github_failing(down)
        assert world.posts == []
        world.advance(ALERT_AFTER.total_seconds() / 60)
        e._github_failing(down)
        e._github_failing(down)
        assert len(world.posts) == 1
        assert "unavailable since" in str(world.posts[0]["text"])
        e._github_working()
        assert "GitHub is back" in str(world.posts[1]["text"])


class TestSlackOutages:
    def test_the_outbox_waits_for_slack_and_keeps_its_order(self, world: World, tmp_path: Path) -> None:
        e = engine(world, tmp_path)
        e.cycle()
        world.advance(1)
        world.add_comment("c1", "kim", "first")
        world.add_comment("c2", "lee", "second")
        world.slack_down = True
        e.cycle()
        e.deliver()
        e.deliver()
        assert (world.posts, len(e.state.outbox)) == ([], 2)

        world.slack_down = False
        e.deliver()
        assert ["first" in json.dumps(world.posts[0]), "second" in json.dumps(world.posts[1])] == [True, True]
        assert e.state.outbox == []

    def test_the_outbox_survives_a_restart(self, world: World, tmp_path: Path) -> None:
        e = engine(world, tmp_path)
        e.cycle()
        world.advance(1)
        world.add_comment("c1", "kim", "first")
        world.slack_down = True
        e.cycle()
        e.deliver()
        world.slack_down = False
        engine(world, tmp_path).deliver()
        assert len(world.posts) == 1
        assert State.load(tmp_path / "state.json").outbox == []

    def test_a_message_slack_refuses_is_dropped_and_the_rest_go_out(self, world: World, tmp_path: Path) -> None:
        e = engine(world, tmp_path)
        e.cycle()
        world.advance(1)
        world.add_comment("c1", "kim", "too long")
        world.add_comment("c2", "lee", "fine")
        world.slack_refuses = "too long"
        e.cycle()
        e.deliver()
        assert len(world.posts) == 1
        assert "fine" in json.dumps(world.posts[0])

    def test_a_deleted_thread_starts_a_new_one(self, world: World, tmp_path: Path) -> None:
        e = engine(world, tmp_path)
        e.cycle()
        e.state.threads[PULL].slack_ts = "9.9"
        world.slack_refuses = "9.9"
        world.advance(1)
        world.add_comment("c1", "kim", "hello")
        e.cycle()
        e.deliver()
        assert "thread_ts" not in world.posts[0]
        assert e.state.threads[PULL].slack_ts == "1.0"


def test_inbox_notifications_are_marked_read_once_synced(world: World, tmp_path: Path) -> None:
    world.inbox = [
        notification(
            "n1", "PullRequest", "Add the widget", "https://api.github.com/repos/acme/app/pulls/7", reason="author"
        )
    ]
    engine(world, tmp_path).cycle()
    assert world.marked_read == ["n1"]


def test_the_review_digest_goes_out_once_a_day(world: World, tmp_path: Path) -> None:
    world.waiting = [waiting(9)]
    digest = Digest(time="09:00", timezone="UTC", weekdays_only=False)
    e = engine(world, tmp_path, notify=[*POSTED, EventKind.REVIEW_DIGEST], digest=digest)
    e.cycle()
    e.cycle()
    e.deliver()
    assert texts(world) == [":eyes: 1 pull request waiting on your review"]


def test_a_dry_run_prints_and_changes_nothing(world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    e = engine(world, tmp_path, dry_run=True)
    e.lookback = minutes(60)
    e.cycle()
    e.deliver()
    assert "From before you started" in capsys.readouterr().out
    assert world.posts == []
    assert world.marked_read == []
    assert not (tmp_path / "state.json").exists()

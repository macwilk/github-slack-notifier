import json
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
lazy from collections.abc import Callable
lazy from pathlib import Path

import httpx2
import pytest

from github_slack_notifications.events import EventKind
from github_slack_notifications.forwarder import ALERT_AFTER, Forwarder
from github_slack_notifications.github import GitHubError
from github_slack_notifications.settings import Mute, Settings
from github_slack_notifications.slack import SlackError, SlackSettings
from github_slack_notifications.state import State
from tests.support import notification, respond


def now() -> datetime:
    return datetime.now(UTC)


class FakeServices:
    """GitHub and Slack as the forwarder sees them, with knobs for what they answer."""

    def __init__(self) -> None:
        self.inbox: list[dict[str, object]] = []
        self.posts: list[str] = []
        self.marked_read: list[str] = []
        self.inbox_requests: list[httpx2.Request] = []
        self.inbox_unchanged = False
        self.inbox_refused = False
        self.failing_post: int | None = None
        self.check_conclusion: str | None = None
        self.merge_state = "BLOCKED"

    def comment_on(self, number: int, updated_at: datetime) -> None:
        self.inbox.append(
            {
                "id": f"pr-{number}",
                "reason": "comment",
                "updated_at": updated_at.isoformat(),
                "subject": {
                    "title": f"Change {number}",
                    "type": "PullRequest",
                    "url": f"https://api.github.com/repos/acme/app/pulls/{number}",
                },
                "repository": {"full_name": "acme/app", "html_url": "https://github.com/acme/app"},
            }
        )

    def finish_run(self, run_id: str, conclusion: str | None) -> None:
        self.check_conclusion = conclusion
        self.inbox.append(
            {
                "id": run_id,
                "reason": "ci_activity",
                "updated_at": now().isoformat(),
                "subject": {"title": "CI workflow run completed for add-widget branch", "type": "CheckSuite"},
                "repository": {"full_name": "acme/app", "html_url": "https://github.com/acme/app"},
            }
        )

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "slack.com":
            return self._slack(request)
        path = request.url.path
        if path == "/notifications":
            return self._notifications(request)
        if request.method == "PATCH":
            self.marked_read.append(path.rpartition("/")[2])
            return httpx2.Response(205)
        return respond(self._github(request))

    def _notifications(self, request: httpx2.Request) -> httpx2.Response:
        self.inbox_requests.append(request)
        stamp = {"Date": format_datetime(now(), usegmt=True)}
        if self.inbox_refused:
            return respond({"message": "Bad credentials"}, status=401)
        if self.inbox_unchanged and "If-Modified-Since" in request.headers:
            return httpx2.Response(304, headers=stamp)
        return respond(self.inbox, headers={**stamp, "Last-Modified": format_datetime(now(), usegmt=True)})

    def _github(self, request: httpx2.Request) -> object:
        path = request.url.path
        routes: dict[str, Callable[[], object]] = {
            "/user": lambda: {"login": "me"},
            "/graphql": lambda: self._graphql(request),
            "/repos/acme/app/pulls": self._pulls_on_branch,
            "/repos/acme/app/commits/abc/check-runs": self._check_runs,
            "/repos/acme/app/actions/runs": lambda: {"workflow_runs": []},
        }
        if path in routes:
            return routes[path]()
        if path.endswith("/reviews"):
            return []
        if path == "/repos/acme/app/issues/comments/1":
            return {"user": {"login": "me"}, "html_url": "mine", "created_at": now().isoformat()}
        return self._pull(int(path.rpartition("/")[2]))

    def _graphql(self, request: httpx2.Request) -> object:
        if "MergeReadiness" in json.loads(request.content)["query"]:
            return {"data": {"repository": {"pullRequest": self._pull_9()}}}
        quiet = {"comments": {"nodes": []}, "timelineItems": {"nodes": []}, "reviews": {"nodes": []}}
        return {"data": {"repository": {"issueOrPullRequest": quiet}}}

    @staticmethod
    def _pulls_on_branch() -> object:
        pull = {"number": 9, "title": "Add the widget", "html_url": "https://github.com/acme/app/pull/9"}
        return [{**pull, "user": {"login": "me"}, "head": {"sha": "abc"}}]

    def _check_runs(self) -> object:
        status = "completed" if self.check_conclusion else "in_progress"
        run = {"id": 1, "name": "build", "html_url": "r", "status": status, "conclusion": self.check_conclusion}
        return {"check_runs": [{**run, "check_suite": {"id": 1}}]}

    @staticmethod
    def _pull(number: int) -> object:
        return {
            "number": number,
            "html_url": f"https://github.com/acme/app/pull/{number}",
            "state": "open",
            "user": {"login": "me" if number == 9 else "kim"},
            "created_at": (now() - timedelta(days=1)).isoformat(),
        }

    def _pull_9(self) -> dict[str, object]:
        return {
            "url": "https://github.com/acme/app/pull/9",
            "number": 9,
            "title": "Add the widget",
            "state": "OPEN",
            "isDraft": False,
            "reviewDecision": "APPROVED",
            "mergeStateStatus": self.merge_state,
            "headRefOid": "abc",
        }

    def _slack(self, request: httpx2.Request) -> httpx2.Response:
        message = json.loads(request.content)
        assert request.url.path == "/api/chat.postMessage", "the forwarder only ever posts"
        assert message["channel"] == "U123", "and only to its one channel"
        if self.failing_post == len(self.posts) + 1:
            self.failing_post = None
            return respond({"ok": False, "error": "internal_error"}, status=500)
        self.posts.append(message["text"])
        return respond({"ok": True})


@pytest.fixture
def services() -> FakeServices:
    return FakeServices()


def forwarder(services: FakeServices, tmp_path: Path, **settings: object) -> Forwarder:
    configured = Settings.model_construct(
        mute=Mute(kinds=[], reasons=[]), state_file=tmp_path / "state.json", slack=SlackSettings(channel="U123")
    ).model_copy(update=settings)
    return Forwarder(configured, transport=httpx2.MockTransport(services.handle))


def test_forwards_each_update_once_and_remembers_it(services: FakeServices, tmp_path: Path) -> None:
    services.comment_on(1, now() - timedelta(minutes=1))
    f = forwarder(services, tmp_path)
    f.poll()
    f.poll()
    assert len(services.posts) == 1
    assert "Change 1" in services.posts[0]
    assert services.marked_read == ["pr-1"]
    state = State.load(tmp_path / "state.json")
    assert state.polled_at is not None
    assert state.last_modified
    assert list(state.handled) == ["pr-1"]


def test_ci_changes_only(services: FakeServices, tmp_path: Path) -> None:
    f = forwarder(services, tmp_path, ci_changes_only=True)
    for run_id, conclusion in [("run-1", "failure"), ("run-2", "failure"), ("run-3", "success")]:
        services.finish_run(run_id, conclusion)
        f.poll()
    assert [post.splitlines()[0] for post in services.posts] == [
        "*<https://github.com/acme/app/pull/9/checks|:red_circle: CI failed: 1 of 1 checks>*",
        "*<https://github.com/acme/app/pull/9/checks|:large_green_circle: CI passed: 1 checks>*",
    ]
    assert "run-2" in services.marked_read, "the unchanged result is marked read without a post"


def test_a_muted_running_state_doesnt_count_as_posted(services: FakeServices, tmp_path: Path) -> None:
    f = forwarder(services, tmp_path, ci_changes_only=True, mute=Mute(kinds=[EventKind.CI_RUNNING], reasons=[]))
    for run_id, conclusion in [("a", "success"), ("b", None), ("c", "success"), ("d", None), ("e", "failure")]:
        services.finish_run(run_id, conclusion)
        f.poll()
    assert ["passed" in services.posts[0], "failed" in services.posts[1], len(services.posts)] == [True, True, 2]


def test_ready_to_merge_is_posted_once_per_head_commit(services: FakeServices, tmp_path: Path) -> None:
    f = forwarder(services, tmp_path)
    services.finish_run("a", "success")
    f.poll()
    assert not any("Ready to merge" in post for post in services.posts)

    services.merge_state = "CLEAN"
    for run_id in ("b", "c"):
        services.finish_run(run_id, "success")
        f.poll()
    assert sum("Ready to merge" in post for post in services.posts) == 1
    assert State.load(tmp_path / "state.json").posted["merge:https://github.com/acme/app/pull/9"] == "abc"


def test_checks_your_pull_for_merging_even_when_its_update_isnt_posted(services: FakeServices, tmp_path: Path) -> None:
    services.merge_state = "CLEAN"
    services.inbox.append(
        {
            "id": "pr-9",
            "reason": "author",
            "updated_at": now().isoformat(),
            "subject": {
                "title": "Add the widget",
                "type": "PullRequest",
                "url": "https://api.github.com/repos/acme/app/pulls/9",
                "latest_comment_url": "https://api.github.com/repos/acme/app/issues/comments/1",
            },
            "repository": {"full_name": "acme/app", "html_url": "https://github.com/acme/app"},
        }
    )
    forwarder(services, tmp_path).poll()
    assert len(services.posts) == 1, "your own comment isn't posted"
    assert "Ready to merge" in services.posts[0]


def test_an_unchanged_inbox_posts_nothing(services: FakeServices, tmp_path: Path) -> None:
    services.comment_on(1, now() - timedelta(minutes=1))
    f = forwarder(services, tmp_path)
    f.poll()
    services.inbox_unchanged = True
    services.comment_on(2, now())
    f.poll()
    assert len(services.posts) == 1


def test_a_failed_post_doesnt_resend_the_ones_before_it(services: FakeServices, tmp_path: Path) -> None:
    services.comment_on(1, now() - timedelta(minutes=2))
    services.comment_on(2, now() - timedelta(minutes=1))
    services.failing_post = 2
    services.inbox_unchanged = True
    f = forwarder(services, tmp_path, batch=False)
    with pytest.raises(SlackError):
        f.poll()
    f.poll()
    assert ["Change 1" in services.posts[0], "Change 2" in services.posts[1], len(services.posts)] == [True, True, 2]
    assert sorted(services.marked_read) == ["pr-1", "pr-2"]


def test_an_unwritable_state_file_fails_up_front(services: FakeServices, tmp_path: Path) -> None:
    f = forwarder(services, tmp_path, state_file=tmp_path / "missing" / "state.json")
    with pytest.raises(FileNotFoundError):
        f.check_state_file()


def test_alerts_once_when_polling_keeps_failing_and_once_when_it_recovers(
    services: FakeServices, tmp_path: Path
) -> None:
    services.inbox_refused = True
    f = forwarder(services, tmp_path)
    with pytest.raises(GitHubError):
        f.poll()
    assert services.posts == [], "one failure isn't worth an alert"

    f.failing_since = now() - ALERT_AFTER
    for _ in range(2):
        with pytest.raises(GitHubError):
            f.poll()
    assert len(services.posts) == 1
    assert "Bad credentials" in services.posts[0]

    services.inbox_refused = False
    f.poll()
    assert "works again" in services.posts[1]


def test_a_lookback_only_applies_to_the_first_poll(services: FakeServices, tmp_path: Path) -> None:
    services.comment_on(1, now() - timedelta(minutes=1))
    services.inbox_unchanged = True
    f = forwarder(services, tmp_path)
    f.lookback = timedelta(days=1)
    f.poll()
    f.poll()
    assert ["If-Modified-Since" in r.headers for r in services.inbox_requests] == [False, True]


def test_skips_muted_reasons_and_repos(tmp_path: Path) -> None:
    f = forwarder(FakeServices(), tmp_path, mute=Mute(kinds=[], reasons=["subscribed"], repos=["Acme/Skip"]))
    assert f._is_wanted(notification(reason="comment"))
    assert not f._is_wanted(notification(reason="subscribed"))
    assert not f._is_wanted(notification(reason="comment", repository={"full_name": "acme/skip", "html_url": "x"}))

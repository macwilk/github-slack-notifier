import time
from datetime import UTC, datetime

import httpx2
import pytest
from pydantic import JsonValue, TypeAdapter

from github_slack_notifications.github import GitHubError, GitHubUnavailableError, web_url
from tests.support import NOON, fake_github, respond

RAW = TypeAdapter(JsonValue)


def flaky(*responses: httpx2.Response | Exception) -> object:
    """Answer with each response in turn, raising the exceptions, then keep repeating the last."""
    remaining = list(responses)

    def handle(_: httpx2.Request) -> httpx2.Response:
        answer = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    return handle


class TestRetries:
    def test_rides_out_a_brief_outage(self) -> None:
        naps: list[float] = []
        gh = fake_github(
            {"/thing": flaky(respond({}, status=502), httpx2.ConnectError("reset"), respond({"ok": 1}))}, naps=naps
        )
        assert gh.get("https://api.github.com/thing", RAW) == {"ok": 1}
        assert naps == [1.0, 3.0]

    def test_gives_up_on_a_long_one_so_the_loop_can_probe(self) -> None:
        gh = fake_github({"/thing": flaky(respond({}, status=503))})
        with pytest.raises(GitHubUnavailableError, match="503"):
            gh.get("https://api.github.com/thing", RAW)

    def test_waits_for_a_short_retry_after(self) -> None:
        naps: list[float] = []
        gh = fake_github(
            {"/thing": flaky(respond({}, status=429, headers={"Retry-After": "7"}), respond({}))}, naps=naps
        )
        gh.get("https://api.github.com/thing", RAW)
        assert naps == [7.0]

    def test_leaves_a_rate_limit_reset_to_the_loop(self) -> None:
        reset = str(int(time.time()) + 1800)
        limited = respond(
            {"message": "API rate limit exceeded"},
            status=403,
            headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": reset},
        )
        gh = fake_github({"/thing": flaky(limited)})
        with pytest.raises(GitHubUnavailableError) as raised:
            gh.get("https://api.github.com/thing", RAW)
        assert raised.value.retry_after is not None
        assert 1700 < raised.value.retry_after <= 1800

    def test_a_secondary_rate_limit_waits_a_minute(self) -> None:
        gh = fake_github(
            {"/thing": flaky(respond({"message": "You have exceeded a secondary rate limit"}, status=403))}
        )
        with pytest.raises(GitHubUnavailableError) as raised:
            gh.get("https://api.github.com/thing", RAW)
        assert raised.value.retry_after == 60.0

    @pytest.mark.parametrize("status", [401, 404, 422])
    def test_doesnt_retry_a_request_github_rejects(self, status: int) -> None:
        naps: list[float] = []
        gh = fake_github({"/thing": flaky(respond({"message": "nope"}, status=status))}, naps=naps)
        with pytest.raises(GitHubError) as raised:
            gh.get("https://api.github.com/thing", RAW)
        assert not isinstance(raised.value, GitHubUnavailableError)
        assert naps == []


class TestGraphQL:
    query = "query Thing { viewer { login } }"

    def test_returns_the_data(self) -> None:
        gh = fake_github({"graphql:Thing": {"data": {"viewer": {"login": "me"}}}})
        assert gh.graphql(self.query, {}, RAW) == {"viewer": {"login": "me"}}

    def test_partial_answers_are_used(self) -> None:
        gh = fake_github({"graphql:Thing": {"data": {"viewer": None}, "errors": [{"message": "one field failed"}]}})
        assert gh.graphql(self.query, {}, RAW) == {"viewer": None}

    @pytest.mark.parametrize(
        "errors",
        [
            [{"message": "Something went wrong while executing your query"}],
            [{"type": "RATE_LIMITED", "message": "slow down"}],
        ],
    )
    def test_transient_errors_are_retried_then_reported_as_unavailable(self, errors: list[dict[str, str]]) -> None:
        naps: list[float] = []
        gh = fake_github({"graphql:Thing": {"data": None, "errors": errors}}, naps=naps)
        with pytest.raises(GitHubUnavailableError):
            gh.graphql(self.query, {}, RAW)

    def test_a_bad_query_is_an_error(self) -> None:
        gh = fake_github({"graphql:Thing": {"data": None, "errors": [{"message": "Field 'x' doesn't exist"}]}})
        with pytest.raises(GitHubError, match="doesn't exist") as raised:
            gh.graphql(self.query, {}, RAW)
        assert not isinstance(raised.value, GitHubUnavailableError)


def test_healthy_checks_once_without_retrying() -> None:
    naps: list[float] = []
    assert fake_github({"/rate_limit": {}}).healthy()
    assert not fake_github({"/rate_limit": flaky(respond({}, status=502))}, naps=naps).healthy()
    assert naps == []


def stub(n: int) -> dict[str, object]:
    return {
        "id": str(n),
        "reason": "comment",
        "updated_at": "2026-06-01T12:00:00Z",
        "subject": {"title": "t", "type": "Issue"},
        "repository": {"full_name": "acme/app", "html_url": "https://github.com/acme/app"},
    }


class TestPoll:
    def test_reads_every_page_and_the_polling_headers(self) -> None:
        def notifications(request: httpx2.Request) -> httpx2.Response:
            if request.url.params.get("page") == "2":
                assert "If-Modified-Since" not in request.headers, "only the first page is conditional"
                return respond([stub(2)])
            assert request.headers["If-Modified-Since"] == "then"
            assert request.url.params["since"] == "2026-06-01T12:00:00Z"
            return respond(
                [stub(1)],
                headers={
                    "Date": "Mon, 01 Jun 2026 12:05:00 GMT",
                    "Last-Modified": "now",
                    "Link": f'<{request.url.copy_merge_params({"page": "2"})}>; rel="next"',
                },
            )

        poll = fake_github({"/notifications": notifications}).poll(NOON, last_modified="then", include_read=False)
        assert [n.id for n in poll.notifications] == ["1", "2"]
        assert poll.last_modified == "now"
        assert poll.server_time == datetime(2026, 6, 1, 12, 5, tzinfo=UTC)

    def test_an_unchanged_inbox(self) -> None:
        poll = fake_github({"/notifications": lambda _: httpx2.Response(304)}).poll(
            NOON, last_modified="then", include_read=True
        )
        assert (poll.unchanged, poll.last_modified, poll.notifications) == (True, "then", [])


@pytest.mark.parametrize(
    ("api_url", "page"),
    [
        ("https://api.github.com/repos/acme/app/pulls/7", "https://github.com/acme/app/pull/7"),
        ("https://api.github.com/repos/acme/app/commits/abc", "https://github.com/acme/app/commit/abc"),
        ("https://api.github.com/repos/acme/app/issues/3", "https://github.com/acme/app/issues/3"),
        ("https://api.github.com/repos/acme/app", "https://github.com/acme/app"),
        ("https://example.com/elsewhere", "https://example.com/elsewhere"),
    ],
)
def test_web_url(api_url: str, page: str) -> None:
    assert web_url(api_url) == page

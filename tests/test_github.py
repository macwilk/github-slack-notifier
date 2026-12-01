from datetime import UTC, datetime, timedelta

import httpx2
import pytest

from github_slack_notifications.github import GitHubError, web_url
from tests.support import NOON, fake_github, respond


def stub(n: int) -> dict[str, object]:
    return {
        "id": str(n),
        "reason": "comment",
        "updated_at": "2026-06-01T12:00:00Z",
        "subject": {"title": "t", "type": "Issue"},
        "repository": {"full_name": "acme/app", "html_url": "https://github.com/acme/app"},
    }


def test_poll_reads_every_page_and_the_polling_headers() -> None:
    def notifications(request: httpx2.Request) -> httpx2.Response:
        if request.url.params.get("page") == "2":
            assert "If-Modified-Since" not in request.headers, "only the first page is conditional"
            return respond([stub(2)])
        assert request.headers["If-Modified-Since"] == "Mon, 01 Jun 2026 11:00:00 GMT"
        assert request.url.params["since"] == "2026-06-01T12:00:00Z"
        assert request.url.params["all"] == "false"
        return respond(
            [stub(1)],
            headers={
                "Date": "Mon, 01 Jun 2026 12:05:00 GMT",
                "Last-Modified": "Mon, 01 Jun 2026 12:04:00 GMT",
                "X-Poll-Interval": "90",
                "Link": f'<{request.url.copy_merge_params({"page": "2"})}>; rel="next"',
            },
        )

    github = fake_github({"/notifications": notifications})
    poll = github.poll(NOON, last_modified="Mon, 01 Jun 2026 11:00:00 GMT", include_read=False)
    assert [n.id for n in poll.notifications] == ["1", "2"]
    assert poll.interval == timedelta(seconds=90)
    assert poll.last_modified == "Mon, 01 Jun 2026 12:04:00 GMT"
    assert poll.server_time == datetime(2026, 6, 1, 12, 5, tzinfo=UTC)


def test_poll_of_an_unchanged_inbox() -> None:
    github = fake_github({"/notifications": lambda _: httpx2.Response(304)})
    poll = github.poll(NOON, last_modified="then", include_read=True)
    assert poll.unchanged
    assert poll.last_modified == "then"
    assert poll.notifications == []


def test_poll_keeps_last_modified_when_github_leaves_it_off() -> None:
    poll = fake_github({"/notifications": []}).poll(NOON, last_modified="then", include_read=True)
    assert poll.last_modified == "then"


def test_poll_failure_points_at_the_token() -> None:
    github = fake_github({"/notifications": lambda _: respond({"message": "Bad credentials"}, status=401)})
    with pytest.raises(GitHubError, match=r"notifications scope.*Bad credentials"):
        github.poll(NOON, last_modified="", include_read=True)


@pytest.mark.parametrize(
    ("api_url", "page"),
    [
        ("https://api.github.com/repos/acme/app/pulls/7", "https://github.com/acme/app/pull/7"),
        ("https://api.github.com/repos/acme/app/commits/abc", "https://github.com/acme/app/commit/abc"),
        ("https://api.github.com/repos/acme/app/issues/3", "https://github.com/acme/app/issues/3"),
        ("https://api.github.com/repos/acme/pulls/pulls/1", "https://github.com/acme/pulls/pull/1"),
        ("https://api.github.com/repos/acme/app", "https://github.com/acme/app"),
        ("https://example.com/elsewhere", "https://example.com/elsewhere"),
    ],
)
def test_web_url(api_url: str, page: str) -> None:
    assert web_url(api_url) == page

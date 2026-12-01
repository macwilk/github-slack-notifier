import json
from collections.abc import Callable

import httpx2
import pytest

from github_slack_notifications.events import Event, EventKind, Link
from github_slack_notifications.slack import Slack, SlackError, SlackSettings, compose, render
from tests.support import respond

type Handler = Callable[[httpx2.Request], httpx2.Response]


def slack(handler: Handler, naps: list[float] | None = None) -> Slack:
    settings = SlackSettings(channel="U123")
    return Slack(
        "xoxb-test", settings, transport=httpx2.MockTransport(handler), sleep=(naps if naps is not None else []).append
    )


def event(**overrides: object) -> Event:
    return Event.model_validate(
        {
            "kind": EventKind.COMMENT,
            "actor": "sam",
            "url": "https://github.com/acme/app/pull/7#issuecomment-5",
            "repo": {"url": "https://github.com/acme/app", "text": "acme/app"},
            "subject": {"url": "https://github.com/acme/app/pull/7", "text": "#7 Fix <this> & that"},
            **overrides,
        }
    )


class TestPost:
    def test_posts_to_the_channel_as_github(self) -> None:
        def handler(request: httpx2.Request) -> httpx2.Response:
            assert request.url.path == "/api/chat.postMessage"
            assert request.headers["Authorization"] == "Bearer xoxb-test"
            message = json.loads(request.content)
            assert (message["channel"], message["text"], message["username"]) == ("U123", "hello", "GitHub")
            assert message["icon_url"].startswith("https://avatars.githubusercontent.com/")
            assert "icon_emoji" not in message
            return respond({"ok": True})

        slack(handler).post("hello")

    def test_waits_out_rate_limits(self) -> None:
        replies = iter([respond({"ok": False, "error": "ratelimited"}, status=429, headers={"Retry-After": "3"})])
        naps: list[float] = []
        slack(lambda _: next(replies, respond({"ok": True})), naps).post("hello")
        assert naps == [3]

    def test_raises_slacks_error(self) -> None:
        with pytest.raises(SlackError, match="channel_not_found"):
            slack(lambda _: respond({"ok": False, "error": "channel_not_found"})).post("hello")


class TestCheckPostOnly:
    @pytest.mark.parametrize("scopes", ["chat:write", "chat:write,chat:write.customize"])
    def test_accepts_a_token_that_can_only_post(self, scopes: str) -> None:
        slack(lambda _: respond({"ok": True}, headers={"x-oauth-scopes": scopes})).check_post_only()

    @pytest.mark.parametrize(
        ("scopes", "error"),
        [
            ("chat:write,im:history", r"more than post \(im:history\)"),
            ("chat:write,commands,app_mentions:read", r"\(app_mentions:read, commands\)"),
        ],
    )
    def test_refuses_a_token_that_can_read_or_be_called(self, scopes: str, error: str) -> None:
        with pytest.raises(SlackError, match=error):
            slack(lambda _: respond({"ok": True}, headers={"x-oauth-scopes": scopes})).check_post_only()

    def test_refuses_when_slack_doesnt_say(self) -> None:
        with pytest.raises(SlackError, match="didn't report"):
            slack(lambda _: respond({"ok": True})).check_post_only()

    def test_reports_a_bad_token(self) -> None:
        with pytest.raises(SlackError, match="invalid_auth"):
            slack(lambda _: respond({"ok": False, "error": "invalid_auth"})).check_post_only()


def test_render_escapes_text_and_lists_failed_checks() -> None:
    failing = event(
        kind=EventKind.CI_FAILED,
        actor="",
        detail="1 of 3 checks",
        url="https://github.com/acme/app/pull/7/checks",
        details=[Link(url="https://github.com/acme/app/runs/9", text="lint")],
    )
    assert render(failing) == (
        "*<https://github.com/acme/app/pull/7/checks|:red_circle: CI failed: 1 of 3 checks>*\n"
        "<https://github.com/acme/app|acme/app> <https://github.com/acme/app/pull/7|#7 Fix &lt;this&gt; &amp; that>\n"
        "• <https://github.com/acme/app/runs/9|lint>"
    )


def test_every_kind_has_a_headline() -> None:
    for kind in EventKind:
        assert render(event(kind=kind, detail="x"))


def test_compose_batches_up_to_the_length_limit() -> None:
    long_events = [event(actor="x" * 1500, notification_ids=[str(i)]) for i in range(3)]
    batched = compose(long_events, batch=True)
    assert [post.notification_ids for post in batched] == [["0", "1"], ["2"]]
    assert len(compose(long_events, batch=False)) == 3

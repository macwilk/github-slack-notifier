import json

import httpx2
import pytest

from github_slack_notifications.events import Event, EventKind, Link
from github_slack_notifications.slack import (
    Message,
    Sent,
    SlackError,
    SlackUnavailableError,
    mrkdwn,
    render,
    struck,
)
from tests.support import NOON, fake_slack, respond


def event(**overrides: object) -> Event:
    return Event.model_validate(
        {
            "id": "c1",
            "kind": EventKind.COMMENT,
            "at": NOON,
            "actor": "sam",
            "url": "https://github.com/acme/app/pull/7#issuecomment-5",
            "repo": {"url": "https://github.com/acme/app", "text": "acme/app"},
            "subject": {"url": "https://github.com/acme/app/pull/7", "text": "#7 Fix <this> & that"},
            **overrides,
        }
    )


class TestPost:
    def test_posts_to_the_channel_as_github(self) -> None:
        sent: list[dict[str, object]] = []

        def handle(request: httpx2.Request) -> httpx2.Response:
            assert request.url.path == "/api/chat.postMessage"
            sent.append(json.loads(request.content))
            return respond({"ok": True, "channel": "D123", "ts": "111.1"})

        assert fake_slack(handle).post("hello") == Sent(channel="D123", ts="111.1")
        assert sent[0]["channel"] == "U123"
        assert sent[0]["username"] == "GitHub"
        assert "thread_ts" not in sent[0]

    def test_replies_in_a_thread(self) -> None:
        sent: list[dict[str, object]] = []

        def handle(request: httpx2.Request) -> httpx2.Response:
            sent.append(json.loads(request.content))
            return respond({"ok": True, "ts": "222.2"})

        fake_slack(handle).post("reply", thread_ts="111.1", broadcast=True)
        assert (sent[0]["thread_ts"], sent[0]["reply_broadcast"]) == ("111.1", True)

    def test_waits_out_a_rate_limit(self) -> None:
        answers = iter([respond({"ok": False, "error": "ratelimited"}, status=429, headers={"Retry-After": "4"})])
        naps: list[float] = []
        fake_slack(lambda _: next(answers, respond({"ok": True, "ts": "1"})), naps=naps).post("hello")
        assert naps == [4.0]

    @pytest.mark.parametrize(
        "answer",
        [
            respond({"ok": False, "error": "internal_error"}),
            respond({"ok": False, "error": "channel_not_found"}),
            httpx2.Response(503, content=b"<html>down</html>"),
        ],
    )
    def test_outages_and_setup_problems_mean_wait(self, answer: httpx2.Response) -> None:
        with pytest.raises(SlackUnavailableError):
            fake_slack(lambda _: answer).post("hello")

    def test_a_message_slack_will_never_take_is_an_error(self) -> None:
        with pytest.raises(SlackError, match="msg_too_long") as raised:
            fake_slack(lambda _: respond({"ok": False, "error": "msg_too_long"})).post("hello")
        assert not isinstance(raised.value, SlackUnavailableError)

    def test_network_failures_mean_wait(self) -> None:
        def handle(_: httpx2.Request) -> httpx2.Response:
            msg = "unreachable"
            raise httpx2.ConnectError(msg)

        with pytest.raises(SlackUnavailableError):
            fake_slack(handle).post("hello")


class TestCheckPostOnly:
    @pytest.mark.parametrize("scopes", ["chat:write", "chat:write,chat:write.customize"])
    def test_accepts_a_token_that_can_only_post(self, scopes: str) -> None:
        fake_slack(lambda _: respond({"ok": True}, headers={"x-oauth-scopes": scopes})).check_post_only()

    @pytest.mark.parametrize(
        ("scopes", "error"),
        [
            ("chat:write,im:history", r"\(im:history\)"),
            ("chat:write,commands,app_mentions:read", r"\(app_mentions:read, commands\)"),
        ],
    )
    def test_refuses_a_token_that_can_read_or_be_called(self, scopes: str, error: str) -> None:
        with pytest.raises(SlackError, match=error):
            fake_slack(lambda _: respond({"ok": True}, headers={"x-oauth-scopes": scopes})).check_post_only()

    def test_refuses_when_slack_doesnt_say(self) -> None:
        with pytest.raises(SlackError, match="didn't report"):
            fake_slack(lambda _: respond({"ok": True})).check_post_only()


TITLE = "*<https://github.com/acme/app/pull/7|#7> Fix &lt;this&gt; &amp; that*"


class TestRender:
    def test_the_title_links_only_the_number_then_what_happened_then_the_comment(self) -> None:
        message = render(
            event(
                actor="greptile-apps[bot]",
                excerpt="P1 **Branches clash**\n\nsee [docs](https://x.dev/a)",
                branch="add-widget into main",
            )
        )
        assert message.sections == (
            TITLE,
            ":speech_balloon: *greptile-apps* <https://github.com/acme/app/pull/7#issuecomment-5|commented>",
            "P1 *Branches clash*\n\nsee <https://x.dev/a|docs>",
        )
        assert message.context == "add-widget into main"
        assert message.text == ":speech_balloon: greptile-apps commented · #7 Fix <this> & that"

    def test_a_review_says_where_and_how_many_more(self) -> None:
        review = event(kind=EventKind.REVIEW_COMMENT, location="widget.py:3", detail="and 2 more comments")
        assert render(review).sections[1] == (
            ":speech_balloon: *sam* <https://github.com/acme/app/pull/7#issuecomment-5|reviewed> "
            "`widget.py:3` and 2 more comments"
        )

    def test_ci_lists_the_failing_checks_with_their_workflow_under_a_red_bar(self) -> None:
        failed = event(
            kind=EventKind.CI_FAILED,
            actor="",
            detail="2 of 3 checks",
            commit="abc1234",
            branch="add-widget into main",
            url="https://github.com/acme/app/pull/7/checks",
            details=[Link(url="https://x/run", text="lint", note="CI"), Link(url="https://v/1", text="Vercel")],
        )
        message = render(failed)
        assert message.sections == (
            TITLE,
            ":red_circle: <https://github.com/acme/app/pull/7/checks|CI failed>",
            "• <https://x/run|lint>  _CI_\n• <https://v/1|Vercel>",
        )
        assert message.context == "2 of 3 checks failed on `abc1234` · add-widget into main"
        assert message.color == "#cf222e"

    def test_titles_are_shown_in_full(self) -> None:
        title = "#7 " + "word " * 30
        assert render(event(subject=Link(url="https://github.com/acme/app/pull/7", text=title))).text.endswith(
            title.strip()
        )

    def test_a_team_review_request_names_the_team(self) -> None:
        team = event(
            kind=EventKind.REVIEW_REQUESTED, actor="kim", detail="acme/platform", target="a review from acme/platform"
        )
        message = render(team)
        assert message.text == ":eyes: kim requested a review from acme/platform · #7 Fix <this> & that"

    def test_the_digest_lists_pull_requests_under_one_linked_line(self) -> None:
        digest = event(
            kind=EventKind.REVIEW_DIGEST,
            detail="2 pull requests",
            url="https://github.com/pulls/review-requested",
            repo=Link(url="", text=""),
            subject=Link(url="https://github.com/pulls/review-requested", text=""),
            details=[Link(url="https://github.com/acme/app/pull/7", text="acme/app #7 Fix it")],
        )
        assert render(digest).sections == (
            ":eyes: <https://github.com/pulls/review-requested|2 pull requests waiting on your review>",
            "• <https://github.com/acme/app/pull/7|acme/app #7 Fix it>",
        )

    def test_anything_without_a_number_is_titled_with_its_repo(self) -> None:
        release = event(kind=EventKind.RELEASE, subject=Link(url="https://github.com/acme/app/releases", text="v2.0"))
        assert render(release).sections[0] == "*<https://github.com/acme/app/releases|acme/app v2.0>*"

    def test_every_kind_renders(self) -> None:
        for kind in EventKind:
            assert render(event(kind=kind, detail="x")).text

    def test_an_event_posts_as_a_colored_attachment_with_no_text_above_it(self) -> None:
        sent: list[dict[str, object]] = []

        def handle(request: httpx2.Request) -> httpx2.Response:
            sent.append(json.loads(request.content))
            return respond({"ok": True, "ts": "1"})

        fake_slack(handle).post(render(event(branch="add-widget into main")))
        line = ":speech_balloon: *sam* <https://github.com/acme/app/pull/7#issuecomment-5|commented>"
        assert "text" not in sent[0]
        assert sent[0]["attachments"] == [
            {
                "color": "#0969da",
                "fallback": ":speech_balloon: sam commented · #7 Fix <this> & that",
                "blocks": [
                    {"type": "section", "text": {"type": "mrkdwn", "text": TITLE}},
                    {"type": "section", "text": {"type": "mrkdwn", "text": line}},
                    {"type": "context", "elements": [{"type": "mrkdwn", "text": "add-widget into main"}]},
                ],
            }
        ]

    def test_others_commits_are_listed(self) -> None:
        committed = event(
            kind=EventKind.COMMITTED,
            actor="kim and greptile-apps",
            detail="2 commits",
            url="https://github.com/acme/app/pull/7/commits",
            details=[Link(url="https://x/c/k1", text="Fix it", note="k1")],
        )
        assert render(committed).sections[1:] == (
            ":arrow_up: *kim and greptile-apps* <https://github.com/acme/app/pull/7/commits|pushed> 2 commits",
            "• <https://x/c/k1|Fix it>  _k1_",
        )

    def test_the_merge_queue_names_who_only_when_someone_did_it(self) -> None:
        removed = event(kind=EventKind.REMOVED_FROM_MERGE_QUEUE, actor="", excerpt="merge conflict")
        assert render(removed).sections[1:] == (":no_entry: Removed from the merge queue", "merge conflict")
        enabled = event(kind=EventKind.AUTO_MERGE_ENABLED, actor="kim")
        assert render(enabled).sections[1] == ":robot_face: Auto-merge turned on by *kim*"

    def test_reactions_lead_with_the_emoji_and_quote_what_they_were_on(self) -> None:
        reacted = event(
            kind=EventKind.REACTED,
            actor="kim and lee",
            detail=":+1: :heart:",
            target="your comment",
            location="widget.py:3",
            excerpt="Rename this",
        )
        line = (
            ":+1: :heart: *kim and lee* reacted to <https://github.com/acme/app/pull/7#issuecomment-5|your comment> "
            "`widget.py:3`"
        )
        assert render(reacted).sections[1:] == (line, "Rename this")
        assert render(reacted).color == "#8250df"

    def test_resolved_and_unresolved(self) -> None:
        resolved = event(kind=EventKind.RESOLVED, actor="greptile-apps[bot]", target="their comment", location="a.py:2")
        assert render(resolved).sections[1] == (
            ":ballot_box_with_check: *greptile-apps* resolved "
            "<https://github.com/acme/app/pull/7#issuecomment-5|their comment> `a.py:2`"
        )
        unresolved = event(
            kind=EventKind.UNRESOLVED, actor="", target="a comment from greptile-apps[bot]", location="a.py:2"
        )
        assert render(unresolved).sections[1] == (
            ":arrows_counterclockwise: <https://github.com/acme/app/pull/7#issuecomment-5|A comment from greptile-apps>"
            " `a.py:2` was unresolved"
        ), "capitalized where it opens the line, and an app under its plain name"

    def test_a_withdrawn_request_is_struck_out_in_grey(self) -> None:
        requested = event(kind=EventKind.REVIEW_REQUESTED, actor="kim", target="your review")
        message = struck(requested, event(kind=EventKind.REVIEW_REQUEST_REMOVED, actor="lee"))
        assert message.sections == (f"~{TITLE}~", "~:eyes: *kim* requested your review~")
        assert (message.context, message.color) == ("*lee* withdrew the review request", "#6e7781")

    def test_editing_a_post(self) -> None:
        sent: list[dict[str, object]] = []

        def handle(request: httpx2.Request) -> httpx2.Response:
            assert request.url.path == "/api/chat.update"
            sent.append(json.loads(request.content))
            return respond({"ok": True})

        fake_slack(handle).update(Sent(channel="D123", ts="111.1"), render(event()))
        assert (sent[0]["channel"], sent[0]["ts"], "text" in sent[0]) == ("D123", "111.1", False)
        assert sent[0]["attachments"]

    def test_plain_text_posts_as_text(self) -> None:
        assert Message(text="plain").attachments() == []


def test_mrkdwn_converts_github_markdown() -> None:
    assert mrkdwn("**bold** __it__ ~~gone~~ [a](https://b.c) <tag> **dangling") == (
        "*bold* _it_ ~gone~ <https://b.c|a> &lt;tag&gt; dangling"
    )

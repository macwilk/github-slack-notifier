from functools import partial
lazy from collections.abc import Callable

import pytest
lazy import httpx2

from github_slack_notifications.activity import ThreadFacts, describe_thread, explain, newest_review
from github_slack_notifications.events import EventKind
from github_slack_notifications.happening import Happening
from tests.support import NOON, PULL_API, PULL_PAGE, fake_github, minutes, notification, respond

K = EventKind
LONG_AGO = NOON - minutes(120)


def muting(*kinds: EventKind) -> Callable[[EventKind], bool]:
    return lambda kind: kind in kinds


facts = partial(ThreadFacts, created_at=LONG_AGO, viewer="me")


def shown(reason: str, f: ThreadFacts) -> EventKind | None:
    happening = explain(notification(reason=reason), f)
    return happening.kind if happening else None


class TestExplain:
    def test_reports_a_merge(self) -> None:
        assert shown("author", facts(finished=Happening(K.MERGED, NOON, "lee"))) is K.MERGED

    def test_says_nothing_about_your_own_merge(self) -> None:
        assert shown("author", facts(finished=Happening(K.MERGED, NOON, "me"))) is None

    def test_a_muted_merge_stays_quiet_but_lets_a_comment_through(self) -> None:
        merged = Happening(K.MERGED, NOON)
        assert shown("author", facts(finished=merged, is_muted=muting(K.MERGED))) is None
        assert shown("review_requested", facts(finished=merged, is_muted=muting(K.MERGED))) is None
        comment = Happening(K.COMMENT, NOON, "sam")
        assert shown("comment", facts(finished=merged, comment=comment, is_muted=muting(K.MERGED))) is K.COMMENT

    def test_a_verdict_outranks_a_comment_made_with_it(self) -> None:
        f = facts(comment=Happening(K.COMMENT, NOON, "sam"), review=Happening(K.APPROVED, NOON, "kim"))
        assert shown("author", f) is K.APPROVED

    def test_a_plain_review_ranks_below_a_comment(self) -> None:
        f = facts(comment=Happening(K.COMMENT, NOON, "sam"), review=Happening(K.REVIEW_COMMENT, NOON, "kim"))
        assert shown("author", f) is K.COMMENT

    def test_the_newest_action_wins(self) -> None:
        f = facts(finished=Happening(K.MERGED, NOON - minutes(2)), comment=Happening(K.COMMENT, NOON, "sam"))
        assert shown("author", f) is K.COMMENT

    @pytest.mark.parametrize(
        ("f", "want"),
        [
            (facts(comment=Happening(K.COMMENT, NOON, "ME")), None),
            (facts(review=Happening(K.REVIEW_COMMENT, NOON, "me")), None),
            (facts(comment=Happening(K.COMMENT, NOON, "me"), review=Happening(K.APPROVED, NOON, "kim")), K.APPROVED),
            (facts(review=Happening(K.APPROVED, NOON, "me"), comment=Happening(K.COMMENT, NOON, "sam")), K.COMMENT),
        ],
    )
    def test_your_own_activity_is_never_shown(self, f: ThreadFacts, want: EventKind | None) -> None:
        assert shown("review_requested", f) is want

    def test_activity_from_before_the_window_doesnt_count(self) -> None:
        assert shown("author", facts(comment=Happening(K.COMMENT, LONG_AGO, "sam"))) is K.UPDATED

    @pytest.mark.parametrize(
        ("reason", "want"),
        [("review_requested", K.REVIEW_REQUESTED), ("assign", K.ASSIGNED), ("team_mention", K.MENTIONED)],
    )
    def test_sticky_reasons_name_themselves(self, reason: str, want: EventKind) -> None:
        assert shown(reason, facts()) is want

    def test_a_new_thread_is_opened(self) -> None:
        assert shown("subscribed", facts(created_at=NOON)) is K.OPENED

    def test_a_late_update_to_a_finished_thread_is_dropped(self) -> None:
        assert shown("comment", facts(finished=Happening(K.CLOSED, LONG_AGO))) is None

    def test_muted_kinds_are_dropped(self) -> None:
        assert shown("review_requested", facts(is_muted=muting(K.REVIEW_REQUESTED))) is None
        assert shown("author", facts(is_muted=muting(K.UPDATED))) is None

    def test_a_merge_read_before_isnt_reported_again(self) -> None:
        f = facts(finished=Happening(K.MERGED, NOON - minutes(2)))
        read_after_merge = notification(reason="comment", last_read_at=NOON - minutes(1))
        read_before_merge = notification(reason="comment", last_read_at=NOON - minutes(10))
        assert explain(read_after_merge, f) is None
        assert explain(read_before_merge, f) == Happening(K.MERGED, NOON - minutes(2))

    def test_reading_after_the_update_doesnt_hide_it(self) -> None:
        n = notification(reason="comment", last_read_at=NOON + minutes(1))
        assert explain(n, facts(comment=Happening(K.COMMENT, NOON, "sam"))) == Happening(K.COMMENT, NOON, "sam")


class TestExplainWithChanges:
    @pytest.mark.parametrize(
        ("reason", "changes", "want"),
        [
            ("author", [Happening(K.EDITED, NOON, "kim", detail="Description")], K.EDITED),
            (
                "author",
                [Happening(K.RENAMED, NOON - minutes(2), "kim"), Happening(K.FORCE_PUSHED, NOON, "lee")],
                K.FORCE_PUSHED,
            ),
            ("author", [Happening(K.EDITED, NOON, "me")], None),
            ("author", [Happening(K.EDITED, LONG_AGO, "kim")], K.UPDATED),
            ("review_requested", [Happening(K.EDITED, NOON, "kim")], K.REVIEW_REQUESTED),
            ("mention", [Happening(K.EDITED, NOON, "me")], None),
            ("review_requested", [Happening(K.FORCE_PUSHED, NOON, "me")], None),
        ],
    )
    def test_changes_explain_quiet_updates(self, reason: str, changes: list[Happening], want: EventKind | None) -> None:
        assert shown(reason, facts(changes=lambda: changes)) is want

    def test_a_muted_change_is_dropped(self) -> None:
        f = facts(changes=lambda: [Happening(K.EDITED, NOON, "kim")], is_muted=muting(K.EDITED))
        assert shown("author", f) is None

    def test_changes_are_only_fetched_when_nothing_else_explains_the_update(self) -> None:
        def changes() -> list[Happening]:
            pytest.fail("fetched changes")

        assert shown("author", facts(comment=Happening(K.COMMENT, NOON, "sam"), changes=changes)) is K.COMMENT


THREAD = {
    "number": 7,
    "html_url": PULL_PAGE,
    "state": "open",
    "user": {"login": "me"},
    "created_at": "2026-06-01T09:00:00Z",
}


class TestDescribeThread:
    def test_names_the_comment_and_your_open_pull(self) -> None:
        comment_url = "/repos/acme/app/issues/comments/5"
        github = fake_github(
            {
                "/repos/acme/app/pulls/7": THREAD,
                comment_url: {
                    "user": {"login": "sam"},
                    "html_url": f"{PULL_PAGE}#issuecomment-5",
                    "created_at": "2026-06-01T12:00:00Z",
                },
                "/repos/acme/app/pulls/7/reviews": [],
            }
        )
        n = notification({"latest_comment_url": f"https://api.github.com{comment_url}"}, reason="comment")
        described = describe_thread(github, n, is_muted=muting())
        assert described.event is not None
        assert (described.event.kind, described.event.actor) == (K.COMMENT, "sam")
        assert described.event.url == f"{PULL_PAGE}#issuecomment-5"
        assert described.event.subject.text == "#7 Add the widget"
        assert str(described.own_pull) == "acme/app#7"

    def test_still_names_your_pull_when_the_update_isnt_shown(self) -> None:
        comment_url = "/repos/acme/app/issues/comments/6"
        github = fake_github(
            {
                "/repos/acme/app/pulls/7": THREAD,
                comment_url: {"user": {"login": "me"}, "html_url": "mine", "created_at": "2026-06-01T12:00:00Z"},
                "/repos/acme/app/pulls/7/reviews": [],
            }
        )
        n = notification({"latest_comment_url": f"https://api.github.com{comment_url}"})
        described = describe_thread(github, n, is_muted=muting())
        assert described.event is None
        assert str(described.own_pull) == "acme/app#7"

    def test_an_issue_isnt_a_pull(self) -> None:
        no_changes = {"comments": {"nodes": []}, "timelineItems": {"nodes": []}}
        github = fake_github(
            {
                "/repos/acme/app/issues/3": {**THREAD, "number": 3},
                "/graphql": {"data": {"repository": {"issueOrPullRequest": no_changes}}},
            }
        )
        n = notification({"type": "Issue", "url": "https://api.github.com/repos/acme/app/issues/3"})
        assert describe_thread(github, n, is_muted=muting()).own_pull is None


def review(review_id: int, login: str, state: str, body: str = "") -> dict[str, object]:
    return {
        "id": review_id,
        "user": {"login": login},
        "html_url": f"{PULL_PAGE}#pullrequestreview-{review_id}",
        "state": state,
        "submitted_at": "2026-06-01T12:00:00Z",
        "body": body,
    }


class TestNewestReview:
    def test_reads_the_last_page(self) -> None:
        last = f"{PULL_API}/reviews?per_page=100&page=4"

        def reviews(request: httpx2.Request) -> httpx2.Response:
            if request.url.params.get("page") == "4":
                return respond([review(1, "old", "COMMENTED", "x"), review(2, "kim", "APPROVED")])
            return respond([review(0, "first", "COMMENTED", "x")], headers={"Link": f'<{last}>; rel="last"'})

        happening = newest_review(fake_github({"/repos/acme/app/pulls/7/reviews": reviews}), PULL_API)
        assert happening == Happening(K.APPROVED, NOON, "kim", f"{PULL_PAGE}#pullrequestreview-2")

    def test_none_without_reviews(self) -> None:
        assert newest_review(fake_github({"/repos/acme/app/pulls/7/reviews": []}), PULL_API) is None

    @pytest.mark.parametrize(
        ("comments", "want"),
        [
            ([{"html_url": "reply", "in_reply_to_id": 3}], Happening(K.REVIEW_REPLY, NOON, "kim", "reply")),
            (
                [{"html_url": "reply", "in_reply_to_id": 3}, {"html_url": "new thread"}],
                Happening(K.REVIEW_COMMENT, NOON, "kim", f"{PULL_PAGE}#pullrequestreview-9"),
            ),
        ],
    )
    def test_a_review_holding_only_replies_is_a_reply(self, comments: list[object], want: Happening) -> None:
        github = fake_github(
            {
                "/repos/acme/app/pulls/7/reviews": [review(9, "kim", "COMMENTED")],
                "/repos/acme/app/pulls/7/reviews/9/comments": comments,
            }
        )
        assert newest_review(github, PULL_API) == want

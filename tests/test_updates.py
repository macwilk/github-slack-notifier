import pytest

from github_slack_notifications.events import EventKind
from github_slack_notifications.state import ThreadState
from github_slack_notifications.threads import PullRequest, Thread
from github_slack_notifications.updates import Rules, Viewer, asks_for, excerpt, people, updates
from tests.support import (
    NOON,
    PULL,
    actor,
    check,
    comment,
    happened,
    issue,
    minutes,
    pull,
    pushed,
    review,
    review_comment,
    status,
)

K = EventKind
ME = Viewer(login="me", teams=frozenset({"acme/platform"}))
EARLIER = NOON - minutes(30)
RULES = Rules(
    is_muted_author=lambda login: login == "vercel[bot]",
    ignored_checks=lambda _: frozenset({"spelling"}),
)


def previous(**fields: object) -> ThreadState:
    return ThreadState.model_validate({"cursor": EARLIER, "seen_at": EARLIER, "head": "abc", **fields})


def kinds(thread: dict[str, object], before: ThreadState | None = None, viewer: Viewer = ME) -> list[EventKind]:
    model = PullRequest.model_validate(thread) if "headRefOid" in thread else Thread.model_validate(thread)
    events, _ = updates(model, before or previous(), viewer, RULES, NOON)
    return [e.kind for e in events]


def run(thread: dict[str, object], before: ThreadState | None = None) -> tuple[list, ThreadState]:
    return updates(PullRequest.model_validate(thread), before or previous(), ME, RULES, NOON)


class TestOnYourPull:
    def test_reports_what_others_do(self) -> None:
        items = [
            comment("c1", "kim", "Looks off"),
            review("r1", "lee", "APPROVED"),
            review("r2", "sam", "CHANGES_REQUESTED", "Not yet"),
            happened("MergedEvent", "m1", "kim"),
        ]
        assert kinds(pull(items=items)) == [K.COMMENT, K.APPROVED, K.CHANGES_REQUESTED, K.MERGED]

    def test_ignores_your_own_activity_and_muted_authors(self) -> None:
        items = [
            comment("c1", "me", "Fixed"),
            comment("c2", "vercel[bot]", "Preview ready"),
            review("r1", "me", "COMMENTED", "x"),
        ]
        assert kinds(pull(items=items)) == []

    def test_reports_bot_reviews_with_their_text(self) -> None:
        body = '<a href=""><img alt="P1" src="badge.svg"></a> **Branches clash** across worktrees'
        events, _ = run(
            pull(
                items=[
                    review(
                        "r1",
                        "greptile-apps[bot]",
                        "COMMENTED",
                        comments=[review_comment("rc", "greptile-apps[bot]", body)],
                    )
                ]
            )
        )
        assert [(e.kind, e.actor, e.excerpt) for e in events] == [
            (K.REVIEW_COMMENT, "greptile-apps[bot]", "P1 **Branches clash** across worktrees")
        ]

    def test_a_review_says_where_it_starts_and_how_many_comments_follow(self) -> None:
        comments = [
            review_comment("rc1", "kim", "Rename this", line=None),
            review_comment("rc2", "kim", "And this"),
            review_comment("rc3", "kim", "This too"),
        ]
        events, _ = run(pull(items=[review("r1", "kim", "COMMENTED", comments=comments)]))
        assert [(e.location, e.detail, e.url, e.branch) for e in events] == [
            ("widget.py:9", "and 2 more comments", f"{PULL}#discussion_rrc1", "add-widget into main")
        ], "an outdated comment falls back to its original line"

    def test_a_review_holding_only_replies_is_a_reply(self) -> None:
        replies = [review_comment("rc1", "kim", "Good point", reply_to="me")]
        events, _ = run(pull(items=[review("r1", "kim", "COMMENTED", comments=replies)]))
        assert [(e.kind, e.url) for e in events] == [(K.REVIEW_REPLY, f"{PULL}#discussion_rrc1")]

    def test_others_changing_your_pull(self) -> None:
        items = [
            happened("RenamedTitleEvent", "e1", "kim", currentTitle="Better title"),
            happened("ConvertToDraftEvent", "e2", "kim"),
            happened("HeadRefForcePushedEvent", "e3", "kim"),
            happened("ReviewDismissedEvent", "e4", "kim", review={"author": actor("lee")}),
        ]
        assert kinds(pull(items=items)) == [K.RENAMED, K.CONVERTED_TO_DRAFT, K.FORCE_PUSHED, K.REVIEW_DISMISSED]

    def test_a_description_edit_by_someone_else(self) -> None:
        edited = pull(lastEditedAt=NOON.isoformat(), editor=actor("greptile-apps[bot]"))
        assert kinds(edited) == [K.EDITED]
        assert kinds(edited, previous(description_edited_at=NOON)) == [], "an edit already seen isn't repeated"
        assert kinds(pull(lastEditedAt=NOON.isoformat(), editor=actor("me"))) == []


class TestCommitsOnYourPull:
    def test_others_commits_since_the_head_you_saw(self) -> None:
        commits = [pushed("abc", "me"), pushed("k1", "kim"), pushed("m1", "me"), pushed("g1", "greptile-apps[bot]")]
        events, _ = run(pull(recentCommits={"nodes": commits}, headRefOid="g1"))
        assert [(e.kind, e.actor, e.detail, [(d.text, d.note) for d in e.details]) for e in events] == [
            (K.COMMITTED, "kim and greptile-apps[bot]", "2 commits", [("Commit k1", "k1"), ("Commit g1", "g1")])
        ]

    def test_your_own_pushes_and_muted_authors_say_nothing(self) -> None:
        commits = [pushed("abc", "me"), pushed("m1", "me"), pushed("v1", "vercel[bot]")]
        assert kinds(pull(recentCommits={"nodes": commits}, headRefOid="v1")) == []

    def test_a_force_push_is_left_to_its_own_event(self) -> None:
        commits = [pushed("k1", "kim"), pushed("k2", "kim")]
        assert kinds(pull(recentCommits={"nodes": commits}, headRefOid="k2")) == []

    def test_only_once_the_head_moves(self) -> None:
        commits = [pushed("k1", "kim"), pushed("abc", "kim")]
        assert kinds(pull(recentCommits={"nodes": commits}), previous(head="")) == [], "a first look posts nothing"
        assert kinds(pull(recentCommits={"nodes": commits})) == []


class TestMergeQueue:
    def test_queue_and_auto_merge_changes_on_your_pull(self) -> None:
        items = [
            happened("AddedToMergeQueueEvent", "q1", "kim"),
            happened("RemovedFromMergeQueueEvent", "q2", "kim", reason="failed checks"),
            happened("AutoMergeEnabledEvent", "a1", "kim"),
            happened("AutoMergeDisabledEvent", "a2", "kim", reason="Base branch was changed"),
        ]
        events, _ = run(pull(items=items))
        assert [(e.kind, e.actor, e.excerpt) for e in events] == [
            (K.ADDED_TO_MERGE_QUEUE, "kim", ""),
            (K.REMOVED_FROM_MERGE_QUEUE, "kim", "failed checks"),
            (K.AUTO_MERGE_ENABLED, "kim", ""),
            (K.AUTO_MERGE_DISABLED, "kim", "Base branch was changed"),
        ]

    def test_your_own_changes_only_when_github_gives_a_reason(self) -> None:
        items = [
            happened("AutoMergeEnabledEvent", "a1", "me"),
            happened("RemovedFromMergeQueueEvent", "q1", "me", reason="checks failed"),
            happened("AutoMergeDisabledEvent", "a2", "me", reason=None),
        ]
        assert kinds(pull(items=items)) == [K.REMOVED_FROM_MERGE_QUEUE]

    def test_github_itself_doing_it(self) -> None:
        removed = happened("RemovedFromMergeQueueEvent", "q1", "kim", reason="merge conflict") | {"actor": None}
        events, _ = run(pull(items=[removed]))
        assert [(e.kind, e.actor) for e in events] == [(K.REMOVED_FROM_MERGE_QUEUE, "")]

    def test_not_on_others_pulls(self) -> None:
        items = [happened("RemovedFromMergeQueueEvent", "q1", "kim", reason="checks failed")]
        assert kinds(pull(items=items) | theirs(viewerSubscription="SUBSCRIBED")) == []


class TestCi:
    def test_posts_when_the_result_changes(self) -> None:
        failing = pull(checks=[check("build", "SUCCESS"), check("lint", "FAILURE"), status("Vercel", "FAILURE")])
        events, state = run(failing)
        assert [(e.kind, e.detail, e.commit, [(d.text, d.note) for d in e.details]) for e in events] == [
            (K.CI_FAILED, "2 of 3 checks", "abc", [("lint", "CI"), ("Vercel", "")])
        ]
        assert state.ci == "ci_failed"
        assert kinds(failing, state) == [], "an unchanged result isn't posted again"

    def test_running_is_told_but_not_remembered(self) -> None:
        running = pull(checks=[check("build", None)])
        events, state = run(running, previous(ci="ci_passed"))
        assert [e.kind for e in events] == [K.CI_RUNNING]
        assert state.ci == "ci_passed", "passing again after running isn't news"

    def test_every_result_is_remembered_whether_or_not_it_was_wanted(self) -> None:
        _, failed = run(pull(checks=[check("lint", "FAILURE")]))
        _, passed = run(pull(checks=[check("lint", "SUCCESS")], headRefOid="def"), failed)
        events, _ = run(pull(checks=[check("lint", "FAILURE")], headRefOid="ghi"), passed)
        assert [e.kind for e in events] == [K.CI_FAILED], "failing again after a pass is told"

    def test_skipped_and_ignored_checks_dont_count(self) -> None:
        checks = [
            check("build", "SUCCESS"),
            check("docs", "SKIPPED"),
            check("spelling", "FAILURE"),
            status("deploy", "SUCCESS"),
        ]
        events, _ = run(pull(checks=checks))
        assert [(e.kind, e.detail) for e in events] == [(K.CI_PASSED, "2 checks")]

    def test_only_for_your_own_pulls(self) -> None:
        assert kinds(pull(author=actor("kim"), checks=[check("lint", "FAILURE")])) == []


class TestMergeState:
    def test_failing_checks_that_arent_required_dont_hold_it_up(self) -> None:
        unstable = pull(reviewDecision="APPROVED", mergeStateStatus="UNSTABLE")
        assert K.READY_TO_MERGE in kinds(unstable)

    def test_ready_to_merge_once_per_head(self) -> None:
        ready = pull(reviewDecision="APPROVED", mergeStateStatus="CLEAN")
        events, state = run(ready, previous(ci="ci_passed"))
        assert [e.kind for e in events] == [K.READY_TO_MERGE]
        assert kinds(ready, state) == []
        assert kinds({**ready, "headRefOid": "def"}, state) == [K.READY_TO_MERGE]

    @pytest.mark.parametrize(
        "fields",
        [
            {"reviewDecision": "REVIEW_REQUIRED", "mergeStateStatus": "CLEAN"},
            {"reviewDecision": "APPROVED", "mergeStateStatus": "BLOCKED"},
            {"reviewDecision": "APPROVED", "mergeStateStatus": "CLEAN", "isDraft": True},
            {"reviewDecision": None, "mergeStateStatus": "CLEAN"},
        ],
    )
    def test_not_ready(self, fields: dict[str, object]) -> None:
        assert K.READY_TO_MERGE not in kinds(pull() | fields)

    def test_approval_counts_where_reviews_are_optional(self) -> None:
        approved = pull(
            reviewDecision=None, mergeStateStatus="CLEAN", latestOpinionatedReviews={"nodes": [{"state": "APPROVED"}]}
        )
        assert K.READY_TO_MERGE in kinds(approved)

    def test_a_conflict_once_per_head(self) -> None:
        conflicting = pull(mergeable="CONFLICTING")
        events, state = run(conflicting)
        assert [e.kind for e in events] == [K.MERGE_CONFLICT]
        assert kinds(conflicting, state) == []


def theirs(**fields: object) -> dict[str, object]:
    """Build a pull request by someone else that you don't follow, with any field overridden."""
    return {"author": actor("kim"), "viewerSubscription": "UNSUBSCRIBED"} | fields


class TestOnOthersThreads:
    def test_quiet_unless_it_concerns_you(self) -> None:
        assert kinds(pull(items=[comment("c1", "lee", "Nice"), happened("MergedEvent", "m1", "kim")]) | theirs()) == []

    def test_mentions_of_you_or_your_team(self) -> None:
        items = [
            comment("c1", "lee", "cc @me"),
            comment("c2", "lee", "@acme/platform thoughts?"),
            comment("c3", "lee", "email me@x.com"),
        ]
        assert kinds(pull(items=items) | theirs()) == [K.MENTIONED, K.MENTIONED]

    def test_review_requests_and_assignments(self) -> None:
        items = [
            happened("ReviewRequestedEvent", "e1", "kim", requestedReviewer=actor("me")),
            happened(
                "ReviewRequestedEvent",
                "e2",
                "kim",
                requestedReviewer={"__typename": "Team", "combinedSlug": "acme/platform"},
            ),
            happened("ReviewRequestedEvent", "e3", "kim", requestedReviewer=actor("lee")),
            happened("AssignedEvent", "e4", "kim", assignee=actor("me")),
        ]
        events, _ = run(pull(items=items) | theirs())
        assert [(e.kind, e.detail) for e in events] == [
            (K.REVIEW_REQUESTED, ""),
            (K.REVIEW_REQUESTED, "acme/platform"),
            (K.ASSIGNED, ""),
        ]

    def test_withdrawn_review_requests_and_assignments(self) -> None:
        items = [
            happened("ReviewRequestRemovedEvent", "e1", "kim", requestedReviewer=actor("me")),
            happened(
                "ReviewRequestRemovedEvent",
                "e2",
                "kim",
                requestedReviewer={"__typename": "Team", "combinedSlug": "acme/platform"},
            ),
            happened("ReviewRequestRemovedEvent", "e3", "kim", requestedReviewer=actor("lee")),
            happened("UnassignedEvent", "e4", "me", assignee=actor("me")),
            happened("UnassignedEvent", "e5", "kim", assignee=actor("lee")),
        ]
        events, _ = run(pull(items=items) | theirs())
        assert [(e.kind, e.detail) for e in events] == [
            (K.REVIEW_REQUEST_REMOVED, ""),
            (K.REVIEW_REQUEST_REMOVED, "acme/platform"),
            (K.UNASSIGNED, ""),
        ], "unassigning yourself still strikes the post"

    def test_replies_to_your_review_comments(self) -> None:
        replies = [review_comment("rc1", "kim", "Done", reply_to="me")]
        assert kinds(pull(items=[review("r1", "kim", "COMMENTED", comments=replies)]) | theirs()) == [K.REVIEW_REPLY]

    def test_everything_on_threads_you_follow(self) -> None:
        following = theirs(viewerSubscription="SUBSCRIBED")
        assert kinds(pull(items=[comment("c1", "lee", "Nice"), happened("MergedEvent", "m1", "kim")]) | following) == [
            K.COMMENT,
            K.MERGED,
        ]

    def test_new_commits_after_your_review(self) -> None:
        events, state = run(pull() | theirs(viewerReviews={"totalCount": 1}, headRefOid="def"))
        assert [(e.kind, e.url) for e in events] == [(K.PUSHED, f"{PULL}/files")]
        assert state.head == "def"
        assert state.reviewing

    def test_issues(self) -> None:
        items = [
            comment("c1", "lee", "ping @me"),
            happened("AssignedEvent", "e1", "kim", assignee=actor("me")),
        ]
        events, state = updates(Thread.model_validate(issue(items=items)), previous(head=""), ME, RULES, NOON)
        assert [e.kind for e in events] == [K.MENTIONED, K.ASSIGNED]
        assert not state.tells_ci, "an issue has no CI of its own"


def test_asks_only_for_what_the_kinds_wanted_need() -> None:
    asks = asks_for([K.COMMENT, K.APPROVED, K.MENTIONED, K.CI_FAILED, K.RELEASE])
    assert asks.pull_items == ("ISSUE_COMMENT", "PULL_REQUEST_REVIEW")
    assert asks.issue_items == ("ISSUE_COMMENT",)
    assert (asks.ci, asks.commits) == (True, False)
    nothing = asks_for([])
    assert (nothing.pull_items, nothing.issue_items, nothing.ci, nothing.commits) == ((), (), False, False)


def test_a_timeline_not_asked_for_counts_as_read() -> None:
    unasked = pull() | {"timelineItems": None}
    _, state = run(unasked)
    assert state.cursor == NOON, "wanting more kinds later doesn't dig up what happened before"


def test_state_moves_the_cursor_and_records_the_thread() -> None:
    later = NOON + minutes(5)
    _, state = run(pull(items=[comment("c1", "kim", "x", at=later)], state="MERGED"))
    assert (state.cursor, state.open, state.mine, state.synced_at) == (later, False, True, NOON)


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("<!-- greptile_comment -->Plain text\n\n\n\nnext paragraph  ", "Plain text\n\nnext paragraph"),
        ("![img](x.png) see <b>this</b>", "see this"),
        ("```py\nif x:\n    go()\n```", "```py\nif x:\n    go()\n```"),
        ('see <a href="https://x.dev/a">the docs</a>', "see [the docs](https://x.dev/a)"),
        (
            (
                '<a href=""><img alt="P1" src="p1.svg"></a> **Clash**\n\n'
                '<a href="https://app.greptile.com/fix"><picture><img alt="Fix in Cursor"></picture></a>'
            ),
            "P1 **Clash**",
        ),
        ("word " * 400, ("word " * 300).strip() + "…"),
    ],
)
def test_excerpt(text: str, want: str) -> None:
    assert excerpt(text) == want


@pytest.mark.parametrize(
    ("names", "want"),
    [
        (["kim"], "kim"),
        (["kim", "greptile-apps[bot]", "kim"], "kim and greptile-apps[bot]"),
        (["kim", "lee", "sam"], "kim, lee and sam"),
    ],
)
def test_people(names: list[str], want: str) -> None:
    assert people(names) == want


def test_viewer_matches_mentions_exactly() -> None:
    assert ME.mentioned_in("thanks @Me!")
    assert not ME.mentioned_in("thanks @meg")
    assert not ME.mentioned_in("me@example.com")


def test_a_review_without_a_submission_time_is_still_pending() -> None:
    pending = {**review("r1", "kim", "PENDING"), "submittedAt": None}
    assert kinds(pull(items=[pending])) == []

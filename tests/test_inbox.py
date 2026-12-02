import httpx2
import pytest

from github_slack_notifications.events import EventKind
from github_slack_notifications.github import GitHubUnavailableError
from github_slack_notifications.inbox import InboxNews, read_inbox
from github_slack_notifications.settings import Mute
from github_slack_notifications.state import State
from tests.support import NOON, fake_github, notification, respond, settings

EVERYTHING = frozenset(EventKind)


def read(
    inbox: list[dict[str, object]],
    *,
    wanted: frozenset[EventKind] = EVERYTHING,
    routes: dict[str, object] | None = None,
) -> InboxNews:
    gh = fake_github({"/notifications": inbox, **(routes or {})})
    return read_inbox(gh, State(), settings(mute=Mute()), wanted, NOON)


def test_pull_requests_and_issues_become_threads_to_sync() -> None:
    news = read(
        [
            notification(1, "PullRequest", url="https://api.github.com/repos/acme/app/pulls/7"),
            notification(2, "Issue", url="https://api.github.com/repos/acme/app/issues/3"),
        ]
    )
    assert news.threads == {"https://github.com/acme/app/pull/7", "https://github.com/acme/app/issues/3"}
    assert (news.events, news.to_mark_read) == ([], ["1", "2"])


def test_muted_reasons_and_repos_are_skipped() -> None:
    inbox = [
        notification(1, "PullRequest", url="https://api.github.com/repos/acme/app/pulls/7", reason="subscribed"),
        notification(
            2,
            "Issue",
            url="https://api.github.com/repos/Acme/Noisy/issues/1",
            repository={"full_name": "Acme/Noisy", "html_url": "https://github.com/Acme/Noisy"},
        ),
        notification(3, "Issue", url="https://api.github.com/repos/acme/app/issues/3"),
    ]
    gh = fake_github({"/notifications": inbox})
    news = read_inbox(gh, State(), settings(mute=Mute(repos=["acme/noisy"])), EVERYTHING, NOON)
    assert news.threads == {"https://github.com/acme/app/issues/3"}


def test_a_failed_workflow_names_its_branch() -> None:
    news = read(
        [
            notification(1, "CheckSuite", "Deploy workflow run failed for main branch"),
            notification(2, "CheckSuite", "CI workflow run succeeded for main branch"),
        ]
    )
    assert [(e.kind, e.subject.text, e.branch) for e in news.events] == [
        (EventKind.CI_FAILED, "Deploy on main", "main")
    ]
    assert news.events[0].url == "https://github.com/acme/app/actions?query=branch%3Amain"


def test_kinds_not_wanted_are_neither_built_nor_looked_up() -> None:
    news = read(
        [
            notification(1, "Release", "v2", url="https://api.github.com/repos/acme/app/releases/9"),
            notification(2, "CheckSuite", "Deploy workflow run failed for main branch"),
            notification(3, "RepositoryVulnerabilityAlert", "lodash"),
        ],
        wanted=frozenset({EventKind.COMMENT}),
    )
    assert news.events == [], "the release isn't fetched, or the fake would fail on an unknown route"
    assert news.to_mark_read == ["1", "2", "3"]


def test_releases_and_other_notifications() -> None:
    news = read(
        [
            notification(1, "Release", "v2", url="https://api.github.com/repos/acme/app/releases/9"),
            notification(2, "RepositoryVulnerabilityAlert", "lodash"),
        ],
        routes={
            "/repos/acme/app/releases/9": {"html_url": "https://github.com/acme/app/releases/v2", "tag_name": "v2"}
        },
    )
    assert [(e.kind, e.subject.text, e.detail) for e in news.events] == [
        (EventKind.RELEASE, "v2", ""),
        (EventKind.OTHER, "lodash", "Repository vulnerability alert"),
    ]


def test_an_outage_isnt_mistaken_for_a_missing_release() -> None:
    with pytest.raises(GitHubUnavailableError):
        read(
            [notification(1, "Release", "v2", url="https://api.github.com/repos/acme/app/releases/9")],
            routes={"/repos/acme/app/releases/9": lambda _: respond({}, status=502)},
        )


def test_an_unchanged_inbox_has_no_news() -> None:
    gh = fake_github({"/notifications": lambda _: httpx2.Response(304)})
    state = State(inbox_last_modified="then", inbox_polled_at=NOON)
    news = read_inbox(gh, state, settings(mute=Mute()), EVERYTHING, NOON)
    assert (news.threads, news.events) == (set(), [])

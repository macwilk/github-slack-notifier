import httpx2

from github_slack_notifications.describe import as_words, describe
from github_slack_notifications.events import EventKind
from tests.support import fake_github, notification


def never(_: EventKind) -> bool:
    return False


def test_describes_a_release() -> None:
    github = fake_github(
        {"/repos/acme/app/releases/9": {"html_url": "https://github.com/acme/app/releases/v2", "tag_name": "v2"}}
    )
    n = notification({"type": "Release", "url": "https://api.github.com/repos/acme/app/releases/9", "title": "v2"})
    event = describe(github, n, is_muted=never, ignored_checks=()).event
    assert event is not None
    assert (event.kind, event.subject.text, event.url) == (
        EventKind.RELEASE,
        "v2",
        "https://github.com/acme/app/releases/v2",
    )


def test_falls_back_to_the_title_when_the_lookup_fails() -> None:
    github = fake_github({"/repos/acme/app/releases/9": lambda _: httpx2.Response(404)})
    n = notification({"type": "Release", "url": "https://api.github.com/repos/acme/app/releases/9", "title": "v2"})
    event = describe(github, n, is_muted=never, ignored_checks=()).event
    assert event is not None
    assert (event.kind, event.detail, event.subject.text) == (EventKind.OTHER, "Release", "v2")
    assert event.url == "https://github.com/acme/app/releases/9"


def test_names_other_subjects_by_type() -> None:
    n = notification({"type": "RepositoryVulnerabilityAlert", "url": None, "title": "lodash"})
    event = describe(fake_github({}), n, is_muted=never, ignored_checks=()).event
    assert event is not None
    assert (event.detail, event.url) == ("Repository vulnerability alert", "https://github.com/acme/app")


def test_as_words() -> None:
    assert as_words("CheckSuite") == "Check suite"

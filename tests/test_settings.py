from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from github_slack_notifications.events import EventKind
from github_slack_notifications.settings import Settings, SettingsError, default_config_path, load_settings

EXAMPLE = Path(__file__).parents[1] / "config.example.yml"


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("GITHUB_TOKEN", "gho_test")
    monkeypatch.setenv("SLACK_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_CHANNEL", "U123")


def config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.yml"
    path.write_text(text)
    return path


def test_the_example_lists_the_defaults() -> None:
    assert load_settings(EXAMPLE).model_dump(exclude={"state_file"}) == Settings().model_dump(exclude={"state_file"})


def test_runs_from_the_environment_alone() -> None:
    settings = load_settings()
    assert (settings.slack.channel, settings.state_file) == ("U123", Path("state.json"))
    assert (settings.notify, settings.mark_read) == ([], False), "nothing is posted or marked read until asked for"


def test_the_environment_wins_over_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = config(tmp_path, "slack:\n  channel: C999\n  threads: false\nmute:\n  already_read: true\n")
    monkeypatch.setenv("NOTIFY", '["merged"]')
    monkeypatch.setenv("MUTE__AUTHORS", '["dependabot[bot]"]')
    monkeypatch.setenv("IGNORE_CHECKS", '{"Acme/App": ["Lint"]}')
    monkeypatch.setenv("DIGEST__TIMEZONE", "America/New_York")
    settings = load_settings(path)
    assert settings.slack.channel == "U123"
    assert not settings.slack.threads
    assert settings.notify == [EventKind.MERGED]
    assert settings.mute.already_read, "keys the environment leaves out keep the file's values"
    assert settings.is_muted_author("Dependabot[bot]")
    assert not settings.is_muted_repo("acme/app")
    assert settings.ignored_checks("acme/app") == {"lint"}
    assert settings.digest.timezone == ZoneInfo("America/New_York")


def test_keeps_state_next_to_the_config_file(tmp_path: Path) -> None:
    assert load_settings(config(tmp_path, "")).state_file == tmp_path / "state.json"


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("mute:\n  repositories: [acme/app]\n", "repositories"),
        ("notify: [merge]\n", "input_value='merge'"),
        ("github_token: gho_x\n", "github_token only come from the environment"),
        ("digest:\n  time: '9am'\n", "isn't a time like 09:00"),
        ("digest:\n  time: 9:30\n", "570 isn't a time like 09:00"),
        ("digest:\n  timezone: Mars/Olympus\n", "isn't a timezone"),
        ("sync_interval: 5\n", "greater than or equal to 15"),
        ("- a list\n", "expected a mapping"),
    ],
)
def test_rejects_a_bad_file(tmp_path: Path, text: str, error: str) -> None:
    with pytest.raises(SettingsError, match=error):
        load_settings(config(tmp_path, text))


def test_ignores_unrelated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://example.com")
    monkeypatch.setenv("MUTE_EVERYTHING", "yes")
    load_settings()


def test_needs_the_tokens_and_a_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SLACK_TOKEN")
    monkeypatch.delenv("SLACK_CHANNEL")
    with pytest.raises(SettingsError, match="SLACK_TOKEN, SLACK_CHANNEL must be set"):
        load_settings()


def test_default_config_path(tmp_path: Path) -> None:
    assert default_config_path() == tmp_path / "xdg" / "github-slack-notifications" / "config.yml"
    Path("config.yml").touch()
    assert default_config_path() == Path("config.yml")

from pathlib import Path

import yaml

from github_slack_notifications.slack import POST_SCOPES

MANIFEST = yaml.safe_load((Path(__file__).parents[1] / "slack-app-manifest.yml").read_text())


def test_the_app_can_only_post() -> None:
    assert MANIFEST["oauth_config"]["scopes"] == {"bot": sorted(POST_SCOPES)}, "no user scopes, so it never acts as you"


def test_nothing_can_reach_the_app() -> None:
    settings, features = MANIFEST["settings"], MANIFEST["features"]
    assert "event_subscriptions" not in settings
    assert "interactivity" not in settings
    assert not settings["socket_mode_enabled"]
    assert "slash_commands" not in features
    assert not features["app_home"]["home_tab_enabled"]
    assert features["app_home"]["messages_tab_read_only_enabled"], "nobody can message it"

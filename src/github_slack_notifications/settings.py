import os
from pathlib import Path
from typing import Self, override

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, model_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

from github_slack_notifications.events import EventKind
from github_slack_notifications.slack import SlackSettings

APP = "github-slack-notifications"
TOKENS = frozenset({"github_token", "slack_token"})


class SettingsError(Exception):
    pass


class Mute(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kinds: list[EventKind] = Field(default_factory=lambda: [EventKind.CI_RUNNING])
    # https://docs.github.com/en/rest/activity/notifications#about-notification-reasons
    reasons: list[str] = Field(
        default_factory=lambda: [
            "approval_requested",
            "invitation",
            "manual",
            "member_feature_requested",
            "security_advisory_credit",
            "security_alert",
            "subscribed",
        ]
    )
    repos: list[str] = Field(default_factory=list)
    already_read: bool = False


class Settings(BaseSettings):
    """Settings from the environment, over the config file, over these defaults.

    Nested keys take a double underscore in the environment, like MUTE__KINDS='["ci_running"]'.
    """

    model_config = SettingsConfigDict(env_nested_delimiter="__", extra="forbid")

    github_token: SecretStr = SecretStr("")
    slack_token: SecretStr = SecretStr("")
    slack_channel: str = ""
    mute: Mute = Field(default_factory=Mute)
    mark_read: bool = True
    oldest_first: bool = True
    batch: bool = True
    ci_changes_only: bool = True
    ignore_checks: dict[str, list[str]] = Field(default_factory=dict)
    state_file: Path = Path("state.json")
    slack: SlackSettings = Field(default_factory=SlackSettings)

    @override
    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # The config file arrives as init values, which the environment overrides.
        return env_settings, init_settings

    @model_validator(mode="after")
    def _slack_channel_wins(self) -> Self:
        if self.slack_channel:
            self.slack.channel = self.slack_channel
        return self

    def is_muted(self, kind: EventKind) -> bool:
        return kind in self.mute.kinds

    def ignored_checks(self, repo: str) -> frozenset[str]:
        return frozenset(
            name.lower()
            for listed, names in self.ignore_checks.items()
            if listed.lower() == repo.lower()
            for name in names
        )


def default_config_path() -> Path:
    """./config.yml if there is one, otherwise the one under $XDG_CONFIG_HOME."""
    if (local := Path("config.yml")).exists():
        return local
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / APP / "config.yml"


def read_settings(path: Path | None = None) -> Settings:
    """Read the config file, if there is one, under the environment.

    A relative state_file sits next to the config file, or in the working directory without one.
    """
    file = path or default_config_path()
    values: object = {}
    if file.exists():
        values = yaml.safe_load(file.read_text()) or {}
    elif path is not None:
        msg = f"{path} doesn't exist"
        raise SettingsError(msg)
    source = file if file.exists() else "settings"
    if not isinstance(values, dict):
        msg = f"{source}: expected a mapping of settings"
        raise SettingsError(msg)
    if tokens := TOKENS & values.keys():
        msg = f"{source}: {', '.join(sorted(tokens))} only come from the environment"
        raise SettingsError(msg)
    try:
        settings = Settings(**values)
    except ValidationError as err:
        msg = f"{source}: {err}"
        raise SettingsError(msg) from err
    if not settings.state_file.is_absolute():
        settings.state_file = (file.parent if file.exists() else Path()) / settings.state_file
    return settings


def load_settings(path: Path | None = None) -> Settings:
    settings = read_settings(path)
    tokens = {"GITHUB_TOKEN": settings.github_token, "SLACK_TOKEN": settings.slack_token}
    missing = [name for name, token in tokens.items() if not token.get_secret_value()]
    if not settings.slack.channel:
        missing.append("SLACK_CHANNEL")
    if missing:
        msg = f"{', '.join(missing)} must be set"
        raise SettingsError(msg)
    return settings

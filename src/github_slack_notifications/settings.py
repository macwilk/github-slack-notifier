import datetime as dt
import os
import re
from functools import cached_property
from pathlib import Path
from typing import Self, override
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

from github_slack_notifications.events import EventKind

APP = "github-slack-notifications"
TOKENS = frozenset({"github_token", "slack_token"})


class SettingsError(Exception):
    pass


class Mute(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Apps react to acknowledge, like Greptile's thumbs-up on every reply to its comments.
    app_reactions: bool = True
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
    authors: list[str] = Field(default_factory=lambda: ["vercel[bot]"])
    already_read: bool = False


class SlackSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel: str = ""
    username: str = "GitHub"
    icon_url: str = "https://avatars.githubusercontent.com/u/9919?s=460&v=4"
    icon_emoji: str = ""
    threads: bool = False
    broadcast: bool = True


class Digest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    time: dt.time = dt.time(9)
    timezone: ZoneInfo = ZoneInfo("UTC")
    weekdays_only: bool = True

    @field_validator("time", mode="before")
    @classmethod
    def _clock_time(cls, value: object) -> object:
        # YAML reads an unquoted 9:30 as the number 570, which would pass for 00:09:30.
        if isinstance(value, dt.time):
            return value
        if not isinstance(value, str) or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value):
            msg = f"{value!r} isn't a time like 09:00"
            raise ValueError(msg)
        return value

    @field_validator("timezone", mode="before")
    @classmethod
    def _known_zone(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        try:
            return ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as err:
            msg = f"{value!r} isn't a timezone like America/New_York"
            raise ValueError(msg) from err


class Settings(BaseSettings):
    """Settings from the environment, over the config file, over these defaults.

    Nested keys take a double underscore in the environment, like DIGEST__TIMEZONE=America/New_York.
    """

    model_config = SettingsConfigDict(env_nested_delimiter="__", extra="forbid")

    github_token: SecretStr = SecretStr("")
    slack_token: SecretStr = SecretStr("")
    slack_channel: str = ""
    # The kinds of event to post. Nothing is posted until it's listed here, so kinds added later stay off.
    notify: list[EventKind] = Field(default_factory=list)
    mute: Mute = Field(default_factory=Mute)
    mark_read: bool = False
    push: bool = True
    sync_interval: int = Field(default=60, ge=15)
    ignore_checks: dict[str, list[str]] = Field(default_factory=dict)
    state_file: Path = Path("state.json")
    slack: SlackSettings = Field(default_factory=SlackSettings)
    digest: Digest = Field(default_factory=Digest)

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

    def is_muted_author(self, login: str) -> bool:
        return login.lower() in self._muted_authors

    def is_muted_repo(self, repo: str) -> bool:
        return repo.lower() in self._muted_repos

    @cached_property
    def _muted_authors(self) -> frozenset[str]:
        return frozenset(author.lower() for author in self.mute.authors)

    @cached_property
    def _muted_repos(self) -> frozenset[str]:
        return frozenset(repo.lower() for repo in self.mute.repos)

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

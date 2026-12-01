import time
from dataclasses import dataclass, field
lazy from collections.abc import Callable

import httpx2
from pydantic import BaseModel, ConfigDict, JsonValue, ValidationError

from github_slack_notifications.events import Event, EventKind, Link

API_URL = "https://slack.com/api"
# The app posts, under the GitHub name and icon, and can't do anything else in Slack.
POST_SCOPES = frozenset({"chat:write", "chat:write.customize"})
# Slack recommends keeping a message's text under 4,000 characters.
MAX_POST_LENGTH = 3500
RATE_LIMIT_RETRIES = 3

HEADLINES: dict[EventKind, tuple[str, str]] = {
    EventKind.MERGED: (":twisted_rightwards_arrows:", "Merged"),
    EventKind.CLOSED: (":no_entry_sign:", "Closed"),
    EventKind.REOPENED: (":recycle:", "Reopened by {actor}"),
    EventKind.OPENED: (":sparkles:", "Opened"),
    EventKind.UPDATED: (":arrows_counterclockwise:", "Updated"),
    EventKind.APPROVED: (":white_check_mark:", "Approved by {actor}"),
    EventKind.CHANGES_REQUESTED: (":warning:", "Changes requested by {actor}"),
    EventKind.REVIEW_COMMENT: (":speech_balloon:", "Review comment from {actor}"),
    EventKind.REVIEW_REPLY: (":speech_balloon:", "Reply from {actor} in a review thread"),
    EventKind.REVIEW_DISMISSED: (":wastebasket:", "Review dismissed by {actor}"),
    EventKind.COMMENT: (":speech_balloon:", "Comment from {actor}"),
    EventKind.REVIEW_REQUESTED: (":eyes:", "Your review is requested"),
    EventKind.ASSIGNED: (":point_right:", "Assigned to you"),
    EventKind.MENTIONED: (":mega:", "You were mentioned"),
    EventKind.EDITED: (":pencil2:", "{detail} edited by {actor}"),
    EventKind.RENAMED: (":pencil2:", "Renamed by {actor}"),
    EventKind.READY_FOR_REVIEW: (":arrow_forward:", "Marked ready for review by {actor}"),
    EventKind.CONVERTED_TO_DRAFT: (":construction:", "Converted to draft by {actor}"),
    EventKind.FORCE_PUSHED: (":arrow_up:", "Force-pushed by {actor}"),
    EventKind.BASE_CHANGED: (":arrow_right_hook:", "Base branch changed by {actor}"),
    EventKind.CI_FAILED: (":red_circle:", "CI failed: {detail}"),
    EventKind.CI_RUNNING: (":hourglass_flowing_sand:", "CI running: {detail}"),
    EventKind.CI_PASSED: (":large_green_circle:", "CI passed: {detail}"),
    EventKind.READY_TO_MERGE: (":tada:", "Ready to merge"),
    EventKind.RELEASE: (":rocket:", "Released"),
    EventKind.OTHER: (":bell:", "{detail}"),
}


class SlackError(Exception):
    pass


class SlackSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel: str = ""
    username: str = "GitHub"
    icon_url: str = "https://avatars.githubusercontent.com/u/9919?s=460&v=4"
    icon_emoji: str = ""


class _Reply(BaseModel):
    ok: bool
    error: str = ""


def escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def link(target: Link) -> str:
    return f"<{target.url}|{escape(target.text)}>" if target.url else escape(target.text)


def headline(e: Event) -> str:
    emoji, template = HEADLINES[e.kind]
    return f"{emoji} {template.format(actor=e.actor, detail=e.detail)}"


def render(e: Event) -> str:
    lines = [f"*{link(Link(url=e.url, text=headline(e)))}*", f"{link(e.repo)} {link(e.subject)}"]
    lines += [f"• {link(d)}" for d in e.details]
    return "\n".join(lines)


@dataclass
class Post:
    text: str
    events: list[Event] = field(default_factory=list)

    @property
    def notification_ids(self) -> list[str]:
        return [i for e in self.events for i in e.notification_ids]


def compose(events: list[Event], *, batch: bool) -> list[Post]:
    """Render events into posts: one each, or batched into as few posts as fit Slack's length limit."""
    posts: list[Post] = []
    for e in events:
        text = render(e)
        if batch and posts and len(posts[-1].text) + 1 + len(text) <= MAX_POST_LENGTH:
            posts[-1].text += "\n" + text
            posts[-1].events.append(e)
        else:
            posts.append(Post(text, [e]))
    return posts


class Slack:
    def __init__(
        self,
        token: str,
        settings: SlackSettings,
        *,
        transport: httpx2.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self._sleep = sleep
        self._http = httpx2.Client(
            base_url=API_URL, timeout=30, transport=transport, headers={"Authorization": f"Bearer {token}"}
        )

    def check_post_only(self) -> None:
        """Fail unless the token can only post, so the app can't read or answer anything in Slack."""
        response = self._http.post("/auth.test")
        self._ok(response)
        if "x-oauth-scopes" not in response.headers:
            msg = "slack: auth.test didn't report the token's scopes"
            raise SlackError(msg)
        scopes = {s.strip() for s in response.headers["x-oauth-scopes"].split(",") if s.strip()}
        if extra := scopes - POST_SCOPES:
            msg = f"slack: the token can do more than post ({', '.join(sorted(extra))}); give the app only chat:write"
            raise SlackError(msg)

    def post(self, text: str) -> None:
        message: dict[str, JsonValue] = {
            "channel": self.settings.channel,
            "text": text,
            "unfurl_links": False,
            "unfurl_media": False,
        }
        if self.settings.username:
            message["username"] = self.settings.username
        if self.settings.icon_url:
            message["icon_url"] = self.settings.icon_url
        elif self.settings.icon_emoji:
            message["icon_emoji"] = self.settings.icon_emoji
        response = self._http.post("/chat.postMessage", json=message)
        for _ in range(RATE_LIMIT_RETRIES):
            if response.status_code != httpx2.codes.TOO_MANY_REQUESTS:
                break
            retry_after = response.headers.get("Retry-After", "")
            self._sleep(max(int(retry_after) if retry_after.isdigit() else 0, 1))
            response = self._http.post("/chat.postMessage", json=message)
        self._ok(response)

    @staticmethod
    def _ok(response: httpx2.Response) -> None:
        try:
            reply = _Reply.model_validate_json(response.content)
        except ValidationError as err:
            msg = f"slack: {response.status_code} {response.reason_phrase}: {err}"
            raise SlackError(msg) from err
        if not reply.ok:
            msg = f"slack: {reply.error}"
            raise SlackError(msg)

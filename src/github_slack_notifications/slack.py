import re
import time
from dataclasses import dataclass
lazy from collections.abc import Callable

import httpx2
from pydantic import BaseModel, JsonValue, ValidationError

from github_slack_notifications.events import Event, EventKind, Link
from github_slack_notifications.retry import UnavailableError, retrying
lazy from github_slack_notifications.settings import SlackSettings

API_URL = "https://slack.com/api"
# The app posts, under the GitHub name and icon, and can't do anything else in Slack.
POST_SCOPES = frozenset({"chat:write", "chat:write.customize"})
# Errors about one message; anything else Slack says means try again later.
MESSAGE_ERRORS = frozenset(
    {
        "msg_too_long",
        "no_text",
        "invalid_blocks",
        "too_many_attachments",
        "thread_not_found",
        "message_not_found",
        "cant_update_message",
        "edit_window_closed",
    }
)

RED, GREEN, PURPLE, BLUE, YELLOW, GREY = "#cf222e", "#1a7f37", "#8250df", "#0969da", "#bf8700", "#6e7781"

# How each kind reads under the title: the emoji, the line, and the color of the bar beside the message.
# {who} is the actor and {by} names them only when there is one, {verb:...} links its words to the comment, review
# or checks, {target} is what it was done to, {location} is the file and line, and {detail} is the kind's extra,
# like "and 2 more comments". Reactions have no emoji of their own: the line starts with theirs.
LAYOUTS: dict[EventKind, tuple[str, str, str]] = {
    EventKind.COMMENT: (":speech_balloon:", "{who} {verb:commented}", BLUE),
    EventKind.REVIEW_COMMENT: (":speech_balloon:", "{who} {verb:reviewed} {location} {detail}", BLUE),
    EventKind.REVIEW_REPLY: (":leftwards_arrow_with_hook:", "{who} {verb:replied} {location}", BLUE),
    EventKind.APPROVED: (":white_check_mark:", "{who} {verb:approved}", GREEN),
    EventKind.CHANGES_REQUESTED: (":warning:", "{who} {verb:requested changes} {location} {detail}", RED),
    EventKind.REVIEW_DISMISSED: (":wastebasket:", "{who} dismissed a review", GREY),
    EventKind.RESOLVED: (":ballot_box_with_check:", "{who} resolved {verb:{target}} {location}", GREEN),
    EventKind.UNRESOLVED: (":arrows_counterclockwise:", "{verb:{target}} {location} was unresolved", YELLOW),
    EventKind.REACTED: ("", "{detail} {who} reacted to {verb:{target}} {location}", PURPLE),
    EventKind.REVIEW_REQUESTED: (":eyes:", "{who} requested {target}", YELLOW),
    EventKind.ASSIGNED: (":point_right:", "{who} assigned you", YELLOW),
    EventKind.MENTIONED: (":mega:", "{who} {verb:mentioned you}", YELLOW),
    EventKind.MERGED: (":twisted_rightwards_arrows:", "{who} merged it", PURPLE),
    EventKind.CLOSED: (":no_entry_sign:", "{who} closed it", GREY),
    EventKind.REOPENED: (":recycle:", "{who} reopened it", GREEN),
    EventKind.READY_FOR_REVIEW: (":arrow_forward:", "{who} marked it ready for review", BLUE),
    EventKind.CONVERTED_TO_DRAFT: (":construction:", "{who} converted it to a draft", GREY),
    EventKind.RENAMED: (":pencil2:", "{who} renamed it", GREY),
    EventKind.BASE_CHANGED: (":arrow_right_hook:", "{who} changed the base branch", GREY),
    EventKind.FORCE_PUSHED: (":arrow_up:", "{who} force-pushed", GREY),
    EventKind.PUSHED: (":arrow_up:", "{verb:New commits} since your review", BLUE),
    EventKind.COMMITTED: (":arrow_up:", "{who} {verb:pushed} {detail}", BLUE),
    EventKind.EDITED: (":pencil2:", "{who} edited the description", GREY),
    EventKind.CI_FAILED: (":red_circle:", "{verb:CI failed}", RED),
    EventKind.CI_RUNNING: (":hourglass_flowing_sand:", "{verb:CI is running}", YELLOW),
    EventKind.CI_PASSED: (":large_green_circle:", "{verb:CI passed}", GREEN),
    EventKind.MERGE_CONFLICT: (":boom:", "{verb:Merge conflict} with the base branch", RED),
    EventKind.READY_TO_MERGE: (":tada:", "{verb:Ready to merge}", GREEN),
    EventKind.ADDED_TO_MERGE_QUEUE: (":vertical_traffic_light:", "Added to the merge queue{by}", BLUE),
    EventKind.REMOVED_FROM_MERGE_QUEUE: (":no_entry:", "Removed from the merge queue{by}", RED),
    EventKind.AUTO_MERGE_ENABLED: (":robot_face:", "Auto-merge turned on{by}", BLUE),
    EventKind.AUTO_MERGE_DISABLED: (":octagonal_sign:", "Auto-merge turned off{by}", YELLOW),
    EventKind.REVIEW_REQUEST_REMOVED: (":heavy_multiplication_x:", "{who} withdrew the review request", GREY),
    EventKind.UNASSIGNED: (":heavy_multiplication_x:", "{who} unassigned you", GREY),
    EventKind.RELEASE: (":rocket:", "Released", PURPLE),
    EventKind.REVIEW_DIGEST: (":eyes:", "{verb:{detail} waiting on your review}", YELLOW),
    EventKind.OTHER: (":bell:", "{detail}", GREY),
}
CI_OUTCOMES = {EventKind.CI_FAILED: "failed", EventKind.CI_PASSED: "passed", EventKind.CI_RUNNING: ""}
_PULL_NUMBER = re.compile(r"(#\d+)\s+(.*)", re.DOTALL)
_VERB = re.compile(r"\{verb:([^}]*)\}")


class SlackError(Exception):
    """Slack turned a message down for good, like one that's too long."""


class SlackUnavailableError(UnavailableError, SlackError):
    """Slack is down or rate limiting, or the token or channel needs fixing, so the message should wait."""


class _Reply(BaseModel):
    ok: bool
    error: str = ""
    channel: str = ""
    ts: str = ""


@dataclass(frozen=True)
class Sent:
    # The conversation's own ID, such as the D... of a DM, which editing the message needs.
    channel: str
    ts: str


def escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def link(target: Link) -> str:
    return f"<{target.url}|{escape(target.text)}>" if target.url else escape(target.text)


def mrkdwn(markdown: str) -> str:
    """Turn GitHub markdown into Slack's: **bold** into *bold*, [text](url) into a Slack link, and so on."""
    text = escape(markdown)
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"<\2|\1>", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)
    text = re.sub(r"__(.+?)__", r"_\1_", text)
    text = re.sub(r"~~(.+?)~~", r"~\1~", text)
    return text.replace("**", "")


def display_name(login: str) -> str:
    return login.removesuffix("[bot]")


def _title(e: Event) -> str:
    """Bold title of the pull request or issue, linked on its number alone."""
    if (pull := _PULL_NUMBER.fullmatch(e.subject.text)) and e.subject.url:
        return f"*{link(Link(url=e.subject.url, text=pull[1]))} {escape(pull[2].strip())}*"
    label = f"{e.repo.text} {e.subject.text}" if e.repo.text else e.subject.text
    return f"*{link(Link(url=e.subject.url, text=label))}*"


def _line(e: Event) -> str:
    emoji, _, _ = LAYOUTS[e.kind]
    return f"{emoji} {_sentence(e)}" if emoji else _sentence(e)


def _sentence(e: Event) -> str:
    _, template, _ = LAYOUTS[e.kind]
    who = f"*{escape(display_name(e.actor))}*"
    filled = (
        template.replace("{who}", who)
        .replace("{by}", f" by {who}" if e.actor else "")
        .replace("{target}", escape(e.target))
        .replace("{location}", f"`{e.location}`" if e.location else "")
        .replace("{detail}", escape(e.detail))
    )
    filled = _VERB.sub(lambda m: link(Link(url=e.url, text=m[1])), filled)
    return " ".join(filled.split())


def _links(e: Event) -> str:
    return "\n".join(f"• {link(d)}" + (f"  _{escape(d.note)}_" if d.note else "") for d in e.details)


def _context(e: Event) -> str:
    """Say how the checks stand on which commit, for CI, then which branch merges into which."""
    parts = []
    if e.kind in CI_OUTCOMES:
        outcome = CI_OUTCOMES[e.kind]
        parts.append(
            " ".join(part for part in (escape(e.detail), outcome, f"on `{e.commit}`" if e.commit else "") if part)
        )
    if e.branch:
        parts.append(escape(e.branch))
    return " · ".join(parts)


def _plain(slack_text: str) -> str:
    """Slack text without its markup, for notifications."""
    text = re.sub(r"<([^|>]+)\|([^>]+)>", r"\2", slack_text)
    text = text.replace("*", "").replace("`", "")
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


@dataclass(frozen=True)
class Message:
    # Notifications and screen readers show this. A message without sections posts it as its whole text.
    text: str
    color: str = ""
    sections: tuple[str, ...] = ()
    context: str = ""

    def attachments(self) -> list[JsonValue]:
        if not self.sections:
            return []
        blocks: list[JsonValue] = [{"type": "section", "text": {"type": "mrkdwn", "text": s}} for s in self.sections]
        if self.context:
            blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": self.context}]})
        return [{"color": self.color, "fallback": self.text, "blocks": blocks}]

    def preview(self) -> str:
        """Show the message as readable text, for dry runs."""
        return "\n".join(_plain(part) for part in (*self.sections, self.context) if part) or self.text


def render(e: Event) -> Message:
    """Lay an event out under a colored bar: the title, what happened, the comment or checks, then the small print."""
    line = _line(e)
    title = _title(e) if e.subject.text else ""
    sections = [title, line] if title else [line]
    if e.excerpt:
        sections.append(mrkdwn(e.excerpt))
    if e.details:
        sections.append(_links(e))
    _, _, color = LAYOUTS[e.kind]
    text = _plain(f"{line} · {title}" if title else line)
    return Message(text=text, color=color, sections=tuple(sections), context=_context(e))


def _content(message: Message) -> dict[str, JsonValue]:
    # With an attachment Slack would show the text above it too, so the attachment's fallback stands in for it.
    if attachments := message.attachments():
        return {"attachments": attachments}
    return {"text": message.text}


def struck(posted: Event, withdrawal: Event) -> Message:
    """Strike out a post that no longer holds, like a review request taken back, saying who took it back."""
    original = render(posted)
    sections = tuple(f"~{section}~" for section in original.sections)
    return Message(text=original.text, color=GREY, sections=sections, context=_sentence(withdrawal))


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
            base_url=API_URL,
            timeout=httpx2.Timeout(30, connect=10),
            transport=transport,
            headers={"Authorization": f"Bearer {token}"},
        )

    def check_post_only(self) -> None:
        """Fail unless the token can only post, so the app can't read or answer anything in Slack."""
        response = self._call("/auth.test", {})
        if "x-oauth-scopes" not in response.headers:
            msg = "slack: auth.test didn't report the token's scopes"
            raise SlackError(msg)
        scopes = {s.strip() for s in response.headers["x-oauth-scopes"].split(",") if s.strip()}
        if extra := scopes - POST_SCOPES:
            msg = f"slack: the token can do more than post ({', '.join(sorted(extra))}); give the app only chat:write"
            raise SlackError(msg)

    def post(self, content: Message | str, *, thread_ts: str = "", broadcast: bool = False) -> Sent:
        """Post a message, in a thread when given one, and say where it went, for replying to it or editing it."""
        posted = content if isinstance(content, Message) else Message(text=content)
        message: dict[str, JsonValue] = {
            "channel": self.settings.channel,
            "unfurl_links": False,
            "unfurl_media": False,
            **_content(posted),
        }
        if thread_ts:
            message |= {"thread_ts": thread_ts, "reply_broadcast": broadcast}
        if self.settings.username:
            message["username"] = self.settings.username
        if self.settings.icon_url:
            message["icon_url"] = self.settings.icon_url
        elif self.settings.icon_emoji:
            message["icon_emoji"] = self.settings.icon_emoji
        reply = _Reply.model_validate_json(self._call("/chat.postMessage", message).content)
        return Sent(channel=reply.channel, ts=reply.ts)

    def update(self, sent: Sent, content: Message) -> None:
        self._call("/chat.update", {"channel": sent.channel, "ts": sent.ts, **_content(content)})

    def _call(self, path: str, body: dict[str, JsonValue]) -> httpx2.Response:
        return retrying(lambda: self._send(path, body), self._sleep)

    def _send(self, path: str, body: dict[str, JsonValue]) -> httpx2.Response:
        try:
            response = self._http.post(path, json=body)
        except httpx2.TransportError as err:
            msg = f"slack: {type(err).__name__}: {err}"
            raise SlackUnavailableError(msg) from err
        if response.status_code == httpx2.codes.TOO_MANY_REQUESTS:
            retry_after = response.headers.get("Retry-After", "")
            msg = "slack: rate limited"
            raise SlackUnavailableError(msg, retry_after=float(retry_after) if retry_after.isdigit() else None)
        try:
            reply = _Reply.model_validate_json(response.content)
        except ValidationError as err:
            msg = f"slack: {response.status_code} {response.reason_phrase}"
            raise SlackUnavailableError(msg) from err
        if not reply.ok:
            msg = f"slack: {reply.error}"
            raise SlackError(msg) if reply.error in MESSAGE_ERRORS else SlackUnavailableError(msg)
        return response

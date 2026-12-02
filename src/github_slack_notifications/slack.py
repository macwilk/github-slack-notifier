import re
import time
from dataclasses import dataclass
from typing import NamedTuple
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


class Layout(NamedTuple):
    """How a kind reads: its emoji, its line under the title, the color of its bar, and its small print.

    In the line and small print, {who} is the actor and {by} names them only when there is one, {verb:...} links
    its words to the comment, review or checks, {target} is what it was done to ({Target} where it opens the line),
    {location} is the file and line, {detail} is the kind's extra, like "and 2 more comments", and {on_commit} names
    the head commit. Reactions have no emoji of their own: the line starts with theirs. The branches always close
    the small print.
    """

    emoji: str
    line: str
    color: str
    small: str = ""


LAYOUTS: dict[EventKind, Layout] = {
    EventKind.COMMENT: Layout(":speech_balloon:", "{who} {verb:commented}", BLUE),
    EventKind.REVIEW_COMMENT: Layout(":speech_balloon:", "{who} {verb:reviewed} {location} {detail}", BLUE),
    EventKind.REVIEW_REPLY: Layout(":leftwards_arrow_with_hook:", "{who} {verb:replied} {location}", BLUE),
    EventKind.APPROVED: Layout(":white_check_mark:", "{who} {verb:approved}", GREEN),
    EventKind.CHANGES_REQUESTED: Layout(":warning:", "{who} {verb:requested changes} {location} {detail}", RED),
    EventKind.REVIEW_DISMISSED: Layout(":wastebasket:", "{who} dismissed a review", GREY),
    EventKind.RESOLVED: Layout(":ballot_box_with_check:", "{who} resolved {verb:{target}} {location}", GREEN),
    EventKind.UNRESOLVED: Layout(":arrows_counterclockwise:", "{verb:{Target}} {location} was unresolved", YELLOW),
    EventKind.REACTED: Layout("", "{detail} {who} reacted to {verb:{target}} {location}", PURPLE),
    EventKind.REVIEW_REQUESTED: Layout(":eyes:", "{who} requested {target}", YELLOW),
    EventKind.ASSIGNED: Layout(":point_right:", "{who} assigned you", YELLOW),
    EventKind.MENTIONED: Layout(":mega:", "{who} {verb:mentioned you}", YELLOW),
    EventKind.MERGED: Layout(":twisted_rightwards_arrows:", "{who} merged it", PURPLE),
    EventKind.CLOSED: Layout(":no_entry_sign:", "{who} closed it", GREY),
    EventKind.REOPENED: Layout(":recycle:", "{who} reopened it", GREEN),
    EventKind.READY_FOR_REVIEW: Layout(":arrow_forward:", "{who} marked it ready for review", BLUE),
    EventKind.CONVERTED_TO_DRAFT: Layout(":construction:", "{who} converted it to a draft", GREY),
    EventKind.RENAMED: Layout(":pencil2:", "{who} renamed it", GREY),
    EventKind.BASE_CHANGED: Layout(":arrow_right_hook:", "{who} changed the base branch", GREY),
    EventKind.FORCE_PUSHED: Layout(":arrow_up:", "{who} force-pushed", GREY),
    EventKind.PUSHED: Layout(":arrow_up:", "{verb:New commits} since your review", BLUE),
    EventKind.COMMITTED: Layout(":arrow_up:", "{who} {verb:pushed} {detail}", BLUE),
    EventKind.EDITED: Layout(":pencil2:", "{who} edited the description", GREY),
    EventKind.CI_FAILED: Layout(":red_circle:", "{verb:CI failed}", RED, "{detail} failed{on_commit}"),
    EventKind.CI_RUNNING: Layout(":hourglass_flowing_sand:", "{verb:CI is running}", YELLOW, "{detail}{on_commit}"),
    EventKind.CI_PASSED: Layout(":large_green_circle:", "{verb:CI passed}", GREEN, "{detail} passed{on_commit}"),
    EventKind.MERGE_CONFLICT: Layout(":boom:", "{verb:Merge conflict} with the base branch", RED),
    EventKind.READY_TO_MERGE: Layout(":tada:", "{verb:Ready to merge}", GREEN),
    EventKind.ADDED_TO_MERGE_QUEUE: Layout(":vertical_traffic_light:", "Added to the merge queue{by}", BLUE),
    EventKind.REMOVED_FROM_MERGE_QUEUE: Layout(":no_entry:", "Removed from the merge queue{by}", RED),
    EventKind.AUTO_MERGE_ENABLED: Layout(":robot_face:", "Auto-merge turned on{by}", BLUE),
    EventKind.AUTO_MERGE_DISABLED: Layout(":octagonal_sign:", "Auto-merge turned off{by}", YELLOW),
    EventKind.REVIEW_REQUEST_REMOVED: Layout(":heavy_multiplication_x:", "{who} withdrew the review request", GREY),
    EventKind.UNASSIGNED: Layout(":heavy_multiplication_x:", "{who} unassigned you", GREY),
    EventKind.RELEASE: Layout(":rocket:", "Released", PURPLE),
    EventKind.REVIEW_DIGEST: Layout(":eyes:", "{verb:{detail} waiting on your review}", YELLOW),
    EventKind.OTHER: Layout(":bell:", "{detail}", GREY),
}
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


def _title(e: Event) -> str:
    """Bold title of the pull request or issue, linked on its number alone."""
    if (pull := _PULL_NUMBER.fullmatch(e.subject.text)) and e.subject.url:
        return f"*{link(Link(url=e.subject.url, text=pull[1]))} {escape(pull[2].strip())}*"
    label = f"{e.repo.text} {e.subject.text}" if e.repo.text else e.subject.text
    return f"*{link(Link(url=e.subject.url, text=label))}*"


def _line(e: Event) -> str:
    layout = LAYOUTS[e.kind]
    line = _fill(layout.line, e)
    return f"{layout.emoji} {line}" if layout.emoji else line


def _fill(template: str, e: Event) -> str:
    who = f"*{escape(e.actor)}*"
    filled = (
        template.replace("{who}", who)
        .replace("{by}", f" by {who}" if e.actor else "")
        .replace("{target}", escape(e.target))
        .replace("{Target}", escape(e.target[:1].upper() + e.target[1:]))
        .replace("{location}", f"`{e.location}`" if e.location else "")
        .replace("{detail}", escape(e.detail))
        .replace("{on_commit}", f" on `{e.commit}`" if e.commit else "")
    )
    filled = _VERB.sub(lambda m: link(Link(url=e.url, text=m[1])), filled)
    # Apps go by their plain names. No login has brackets, so only an app's suffix matches.
    return " ".join(filled.replace("[bot]", "").split())


def _links(e: Event) -> str:
    return "\n".join(f"• {link(d)}" + (f"  _{escape(d.note)}_" if d.note else "") for d in e.details)


def _context(e: Event) -> str:
    """Give the small print: the kind's own, like how the checks stand, then which branch merges into which."""
    parts = [_fill(LAYOUTS[e.kind].small, e), escape(e.branch)]
    return " · ".join(part for part in parts if part)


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
    color = LAYOUTS[e.kind].color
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
    return Message(
        text=original.text, color=GREY, sections=sections, context=_fill(LAYOUTS[withdrawal.kind].line, withdrawal)
    )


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
        _, headers = self._call("/auth.test", {})
        if "x-oauth-scopes" not in headers:
            msg = "slack: auth.test didn't report the token's scopes"
            raise SlackError(msg)
        scopes = {s.strip() for s in headers["x-oauth-scopes"].split(",") if s.strip()}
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
        reply, _ = self._call("/chat.postMessage", message)
        return Sent(channel=reply.channel, ts=reply.ts)

    def update(self, sent: Sent, content: Message) -> None:
        self._call("/chat.update", {"channel": sent.channel, "ts": sent.ts, **_content(content)})

    def _call(self, path: str, body: dict[str, JsonValue]) -> tuple[_Reply, httpx2.Headers]:
        return retrying(lambda: self._send(path, body), self._sleep)

    def _send(self, path: str, body: dict[str, JsonValue]) -> tuple[_Reply, httpx2.Headers]:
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
        return reply, response.headers

import logging
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from functools import cached_property
from typing import Any
from urllib.parse import urlencode
lazy from collections.abc import Callable, Iterator, Mapping

import httpx2
from pydantic import BaseModel, Field, JsonValue, TypeAdapter, ValidationError

from github_slack_notifications.retry import UnavailableError, retrying

logger = logging.getLogger(__name__)

API_URL = "https://api.github.com"
WEB_URL = "https://github.com"
SECONDARY_LIMIT_WAIT = 60.0
TRANSIENT_GRAPHQL_ERRORS = ("something went wrong", "timeout", "timedout", "try again")


class GitHubError(Exception):
    """A request GitHub turned down for a reason that retrying won't fix."""


class GitHubUnavailableError(UnavailableError, GitHubError):
    """GitHub is down, unreachable or rate limiting, so the request is worth sending again later."""


FETCH_ERRORS = (GitHubError, httpx2.HTTPError, ValidationError)


class User(BaseModel):
    login: str


class Repository(BaseModel):
    full_name: str
    html_url: str


class Subject(BaseModel):
    title: str
    type: str
    url: str | None = None


class Notification(BaseModel):
    id: str
    reason: str
    updated_at: datetime
    subject: Subject
    repository: Repository


class Poll(BaseModel):
    notifications: list[Notification] = Field(default_factory=list)
    unchanged: bool = False
    last_modified: str = ""
    server_time: datetime


class _GraphQLError(BaseModel):
    message: str
    type: str = ""


class _GraphQLReply(BaseModel):
    # Left as parsed, to be checked once against the shape the caller expects.
    data: Any = None
    errors: list[_GraphQLError] = Field(default_factory=list)


_USER = TypeAdapter(User)
_NOTIFICATIONS = TypeAdapter(list[Notification])


def failure_of(method: str, url: str, response: httpx2.Response) -> GitHubError | None:
    """Say why a response failed, as worth retrying or not, or return None when it succeeded."""
    if not response.is_error:
        return None
    reason = f"{method} {url}: {response.status_code} {response.reason_phrase}: {response.text[:300].strip()}"
    retry_after = response.headers.get("Retry-After", "")
    if response.headers.get("X-RateLimit-Remaining") == "0":
        reset = float(response.headers.get("X-RateLimit-Reset") or 0)
        return GitHubUnavailableError(reason, retry_after=max(reset - time.time(), 1.0))
    if retry_after.isdigit():
        return GitHubUnavailableError(reason, retry_after=float(retry_after))
    if response.status_code in {httpx2.codes.FORBIDDEN, httpx2.codes.TOO_MANY_REQUESTS} and (
        "rate limit" in response.text.lower()
    ):
        return GitHubUnavailableError(reason, retry_after=SECONDARY_LIMIT_WAIT)
    if response.status_code == httpx2.codes.TOO_MANY_REQUESTS or response.is_server_error:
        return GitHubUnavailableError(reason)
    return GitHubError(reason)


class GitHub:
    def __init__(
        self,
        token: str,
        *,
        transport: httpx2.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._sleep = sleep
        self._http = httpx2.Client(
            timeout=httpx2.Timeout(30, connect=10),
            follow_redirects=True,
            transport=transport,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )

    def retrying[T](self, attempt: Callable[[], T]) -> T:
        return retrying(attempt, self._sleep)

    def request(
        self, method: str, url: str, *, headers: Mapping[str, str] | None = None, json: JsonValue = None
    ) -> httpx2.Response:
        return self.retrying(lambda: self.send(method, url, headers=headers, json=json))

    def send(
        self, method: str, url: str, *, headers: Mapping[str, str] | None = None, json: JsonValue = None
    ) -> httpx2.Response:
        """Make one attempt at a request, without retrying."""
        try:
            response = self._http.request(method, url, headers=headers, json=json)
        except httpx2.TransportError as err:
            msg = f"{method} {url}: {type(err).__name__}: {err}"
            raise GitHubUnavailableError(msg) from err
        if (failure := failure_of(method, url, response)) is not None:
            raise failure
        return response

    def get[T](self, url: str, adapter: TypeAdapter[T]) -> T:
        return adapter.validate_json(self.request("GET", url).content)

    def _and_following(self, response: httpx2.Response) -> Iterator[httpx2.Response]:
        yield response
        while next_url := response.links.get("next", {}).get("url"):
            response = self.request("GET", next_url)
            yield response

    def graphql[T](self, query: str, variables: Mapping[str, JsonValue], adapter: TypeAdapter[T]) -> T:
        return self.retrying(lambda: self._graphql(query, variables, adapter))

    def _graphql[T](self, query: str, variables: Mapping[str, JsonValue], adapter: TypeAdapter[T]) -> T:
        response = self.send("POST", f"{API_URL}/graphql", json={"query": query, "variables": dict(variables)})
        reply = _GraphQLReply.model_validate_json(response.content)
        if reply.errors:
            message = "GraphQL: " + "; ".join(e.message for e in reply.errors)
            if any(e.type == "RATE_LIMITED" for e in reply.errors):
                raise GitHubUnavailableError(message, retry_after=SECONDARY_LIMIT_WAIT)
            if reply.data is None:
                if any(hint in message.lower() for hint in TRANSIENT_GRAPHQL_ERRORS):
                    raise GitHubUnavailableError(message)
                raise GitHubError(message)
            logger.warning("partial GraphQL answer: %s", message)
        return adapter.validate_python(reply.data)

    def healthy(self) -> bool:
        """Check GitHub answers at all, with a call that doesn't count against the rate limit."""
        try:
            self.send("GET", f"{API_URL}/rate_limit")
        except GitHubError:
            return False
        return True

    @cached_property
    def login(self) -> str:
        return self.get(f"{API_URL}/user", _USER).login

    def poll(self, since: datetime, *, last_modified: str, include_read: bool) -> Poll:
        """Fetch the notifications updated after since.

        Passing the Last-Modified of the previous poll lets an unchanged inbox answer 304, which GitHub doesn't
        count against the rate limit.
        """
        query = urlencode({"since": rfc3339(since), "all": str(include_read).lower(), "per_page": 50})
        headers = {"If-Modified-Since": last_modified} if last_modified else None
        first = self.request("GET", f"{API_URL}/notifications?{query}", headers=headers)

        poll = Poll(server_time=datetime.now(UTC))
        if date := first.headers.get("Date"):
            poll.server_time = parsedate_to_datetime(date)
        if first.status_code == httpx2.codes.NOT_MODIFIED:
            poll.unchanged, poll.last_modified = True, last_modified
            return poll
        # GitHub leaves Last-Modified off an empty inbox, and the previous one still works for the next poll.
        poll.last_modified = first.headers.get("Last-Modified", last_modified)
        poll.notifications = [
            n for page in self._and_following(first) for n in _NOTIFICATIONS.validate_json(page.content)
        ]
        return poll

    def mark_read(self, thread_id: str) -> None:
        self.request("PATCH", f"{API_URL}/notifications/threads/{thread_id}")


def rfc3339(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def web_url(api_url: str) -> str:
    """Turn a REST API URL into the github.com page for the same thing."""
    path = api_url.removeprefix(f"{API_URL}/repos/")
    if path == api_url:
        return api_url
    owner, repo, *rest = path.split("/")
    if rest:
        rest[0] = {"pulls": "pull", "commits": "commit"}.get(rest[0], rest[0])
    return "/".join([WEB_URL, owner, repo, *rest])

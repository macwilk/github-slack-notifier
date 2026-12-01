from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from functools import cached_property
from urllib.parse import urlencode
lazy from collections.abc import Iterator, Mapping

import httpx2
from pydantic import BaseModel, Field, JsonValue, TypeAdapter, ValidationError

API_URL = "https://api.github.com"
WEB_URL = "https://github.com"
DEFAULT_POLL_INTERVAL = timedelta(minutes=1)


class GitHubError(Exception):
    pass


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
    latest_comment_url: str | None = None


class Notification(BaseModel):
    id: str
    reason: str
    updated_at: datetime
    last_read_at: datetime | None = None
    subject: Subject
    repository: Repository


class Poll(BaseModel):
    notifications: list[Notification] = Field(default_factory=list)
    unchanged: bool = False
    last_modified: str = ""
    server_time: datetime
    interval: timedelta = DEFAULT_POLL_INTERVAL


class _GraphQLError(BaseModel):
    message: str


class _GraphQLReply(BaseModel):
    data: JsonValue = None
    errors: list[_GraphQLError] = Field(default_factory=list)


_USER = TypeAdapter(User)
_NOTIFICATIONS = TypeAdapter(list[Notification])


class GitHub:
    def __init__(self, token: str, *, api_url: str = API_URL, transport: httpx2.BaseTransport | None = None) -> None:
        self.api_url = api_url
        self._http = httpx2.Client(
            timeout=30,
            follow_redirects=True,
            transport=transport,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )

    def request(
        self, method: str, url: str, *, headers: Mapping[str, str] | None = None, json: JsonValue = None
    ) -> httpx2.Response:
        response = self._http.request(method, url, headers=headers, json=json)
        if response.is_error:
            msg = f"{method} {url}: {response.status_code} {response.reason_phrase}: {response.text[:300].strip()}"
            raise GitHubError(msg)
        return response

    def get[T](self, url: str, adapter: TypeAdapter[T]) -> T:
        return adapter.validate_json(self.request("GET", url).content)

    def pages(self, url: str) -> Iterator[httpx2.Response]:
        return self._and_following(self.request("GET", url))

    def _and_following(self, response: httpx2.Response) -> Iterator[httpx2.Response]:
        yield response
        while next_url := response.links.get("next", {}).get("url"):
            response = self.request("GET", next_url)
            yield response

    def graphql[T](self, query: str, variables: Mapping[str, JsonValue], adapter: TypeAdapter[T]) -> T:
        response = self.request("POST", f"{self.api_url}/graphql", json={"query": query, "variables": dict(variables)})
        reply = _GraphQLReply.model_validate_json(response.content)
        if reply.errors:
            msg = "GraphQL: " + "; ".join(e.message for e in reply.errors)
            raise GitHubError(msg)
        return adapter.validate_python(reply.data)

    @cached_property
    def login(self) -> str:
        return self.get(f"{self.api_url}/user", _USER).login

    def poll(self, since: datetime, *, last_modified: str, include_read: bool) -> Poll:
        """Fetch the notifications updated after since.

        Passing the Last-Modified of the previous poll lets an unchanged inbox answer 304, which GitHub doesn't
        count against the rate limit.
        """
        query = urlencode({"since": rfc3339(since), "all": str(include_read).lower(), "per_page": 50})
        headers = {"If-Modified-Since": last_modified} if last_modified else None
        try:
            first = self.request("GET", f"{self.api_url}/notifications?{query}", headers=headers)
        except GitHubError as err:
            msg = f"reading notifications failed, check the token has the notifications scope: {err}"
            raise GitHubError(msg) from err

        poll = Poll(server_time=datetime.now(UTC))
        if date := first.headers.get("Date"):
            poll.server_time = parsedate_to_datetime(date)
        if (interval := first.headers.get("X-Poll-Interval", "")).isdigit():
            poll.interval = timedelta(seconds=int(interval))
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
        self.request("PATCH", f"{self.api_url}/notifications/threads/{thread_id}")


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

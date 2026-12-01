import json
from datetime import UTC, datetime, timedelta
lazy from collections.abc import Mapping

import httpx2
import pytest

from github_slack_notifications.github import API_URL, GitHub, Notification

NOON = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
REPO = "acme/app"
PULL_API = f"{API_URL}/repos/{REPO}/pulls/7"
PULL_PAGE = f"https://github.com/{REPO}/pull/7"


def minutes(n: float) -> timedelta:
    return timedelta(minutes=n)


def respond(body: object, *, status: int = 200, headers: Mapping[str, str] | None = None) -> httpx2.Response:
    return httpx2.Response(status, content=json.dumps(body).encode(), headers=headers)


def fake_github(routes: Mapping[str, object]) -> GitHub:
    """Build a GitHub client signed in as "me" that answers each API path from routes and fails on any other.

    A route is the JSON to answer with, or a function from the request to the response.
    """
    routes = {"/user": {"login": "me"}, **routes}

    def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.path not in routes:
            pytest.fail(f"unexpected {request.method} {request.url}")
        route = routes[request.url.path]
        if not callable(route):
            return respond(route)
        response = route(request)
        assert isinstance(response, httpx2.Response)
        return response

    return GitHub("test-token", transport=httpx2.MockTransport(handle))


def notification(subject: Mapping[str, object] | None = None, **fields: object) -> Notification:
    """Build a notification about PR 7 on acme/app, updated at noon, with any field overridden."""
    return Notification.model_validate(
        {
            "id": "1",
            "reason": "author",
            "updated_at": NOON,
            "subject": {"title": "Add the widget", "type": "PullRequest", "url": PULL_API, **(subject or {})},
            "repository": {"full_name": REPO, "html_url": f"https://github.com/{REPO}"},
            **fields,
        }
    )

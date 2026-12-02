import json
from collections import Counter
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta

import httpx2
import pytest

from github_slack_notifications.github import GitHub
from github_slack_notifications.settings import Settings, SlackSettings
from github_slack_notifications.slack import Slack

NOON = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
REPO = "acme/app"
PULL = f"https://github.com/{REPO}/pull/7"
ISSUE = f"https://github.com/{REPO}/issues/3"

type Handler = Callable[[httpx2.Request], httpx2.Response]


def minutes(n: float) -> timedelta:
    return timedelta(minutes=n)


def iso(t: datetime) -> str:
    return t.isoformat()


def respond(body: object, *, status: int = 200, headers: Mapping[str, str] | None = None) -> httpx2.Response:
    return httpx2.Response(status, content=json.dumps(body).encode(), headers=headers)


def no_sleep(_: float) -> None:
    pass


def operation_of(query: str) -> str:
    """Name the GraphQL operation a query runs, like "SyncPullRequest"."""
    return query.split("query ", 1)[1].split("(", 1)[0].split("{", 1)[0].strip()


def fake_github(routes: Mapping[str, object], *, naps: list[float] | None = None) -> GitHub:
    """Build a GitHub client signed in as "me" that answers each API path from routes and fails on any other.

    A route is the JSON to answer with, or a function from the request to the response. GraphQL requests are
    routed by their operation name, like "graphql:SyncPullRequest".
    """
    routes = {"/user": {"login": "me"}, **routes}

    def handle(request: httpx2.Request) -> httpx2.Response:
        key = request.url.path
        if key == "/graphql":
            key = "graphql:" + operation_of(json.loads(request.content)["query"])
        if key not in routes:
            pytest.fail(f"unexpected {request.method} {request.url} ({key})")
        route = routes[key]
        if not callable(route):
            return respond(route)
        response = route(request)
        assert isinstance(response, httpx2.Response)
        return response

    return GitHub("test-token", transport=httpx2.MockTransport(handle), sleep=(naps if naps is not None else []).append)


def fake_slack(handler: Handler, *, naps: list[float] | None = None, **settings: object) -> Slack:
    configured = SlackSettings.model_validate({"channel": "U123", **settings})
    sleep = (naps if naps is not None else []).append
    return Slack("xoxb-test", configured, transport=httpx2.MockTransport(handler), sleep=sleep)


def settings(**overrides: object) -> Settings:
    return Settings.model_construct().model_copy(update=overrides)


def actor(login: str) -> dict[str, str]:
    if login.endswith("[bot]"):
        return {"__typename": "Bot", "login": login.removesuffix("[bot]")}
    return {"__typename": "User", "login": login}


def comment(node_id: str, login: str, body: str, at: datetime = NOON) -> dict[str, object]:
    return {
        "__typename": "IssueComment",
        "id": node_id,
        "url": f"{PULL}#issuecomment-{node_id}",
        "createdAt": iso(at),
        "author": actor(login),
        "body": body,
    }


def review(
    node_id: str,
    login: str,
    state: str,
    body: str = "",
    *,
    comments: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "__typename": "PullRequestReview",
        "id": node_id,
        "url": f"{PULL}#pullrequestreview-{node_id}",
        "createdAt": iso(NOON),
        "submittedAt": iso(NOON),
        "state": state,
        "body": body,
        "author": actor(login),
        "comments": {"nodes": comments or []},
    }


def review_comment(
    node_id: str, login: str, body: str, *, reply_to: str | None = None, **fields: object
) -> dict[str, object]:
    """Build a review comment on widget.py line 3, first written against line 9."""
    return {
        "id": node_id,
        "url": f"{PULL}#discussion_r{node_id}",
        "createdAt": iso(NOON),
        "body": body,
        "path": "widget.py",
        "line": 3,
        "originalLine": 9,
        "author": actor(login),
        "replyTo": {"author": actor(reply_to)} if reply_to else None,
        **fields,
    }


def page(nodes: list[dict[str, object]], *, next_cursor: str | None = None) -> dict[str, object]:
    """Build one page of a GraphQL connection, the last unless next_cursor says where the next starts."""
    return {"pageInfo": {"hasNextPage": next_cursor is not None, "endCursor": next_cursor}, "nodes": nodes}


def found_pull(rollup: str = "SUCCESS", **fields: object) -> dict[str, object]:
    """Build PR 7 as a discovery search finds it: open, at head abc, with its CI rollup's state."""
    return {
        "__typename": "PullRequest",
        "url": PULL,
        "updatedAt": iso(NOON),
        "state": "OPEN",
        "headRefOid": "abc",
        "mergeable": "MERGEABLE",
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": rollup}}}]},
        **fields,
    }


def waiting(number: int, created: datetime = NOON) -> dict[str, object]:
    """Build a pull request by kim waiting on your review, as the digest's search finds it."""
    return parent(number, author="kim") | {"title": f"Change {number}", "createdAt": iso(created)}


def notification(
    n: int | str, subject_type: str, title: str = "", url: str | None = None, **fields: object
) -> dict[str, object]:
    """Build an inbox notification on acme/app, about a comment unless fields say otherwise."""
    return {
        "id": str(n),
        "reason": "comment",
        "updated_at": NOON.isoformat(),
        "subject": {"title": title, "type": subject_type, "url": url},
        "repository": {"full_name": REPO, "html_url": f"https://github.com/{REPO}"},
    } | fields


def pushed(oid: str, login: str) -> dict[str, object]:
    """Build a commit on a pull request's branch, written by an app when the login ends in [bot]."""
    author = (
        {"name": login, "user": None} if login.endswith("[bot]") else {"name": login.title(), "user": {"login": login}}
    )
    return {
        "commit": {
            "oid": oid,
            "abbreviatedOid": oid[:7],
            "messageHeadline": f"Commit {oid}",
            "url": f"https://github.com/{REPO}/commit/{oid}",
            "author": author,
        }
    }


def parent(number: int = 7, author: str = "me") -> dict[str, object]:
    """Build the pull request a reacted-to or resolved thing belongs to, as GitHub answers for its details."""
    return {
        "url": f"https://github.com/{REPO}/pull/{number}",
        "number": number,
        "title": "Add the widget",
        "headRefName": "add-widget",
        "baseRefName": "main",
        "repository": {"nameWithOwner": REPO, "url": f"https://github.com/{REPO}"},
        "author": actor(author),
    }


def review_thread(node_id: str, starter: str, *, resolved_by: str | None = None, **fields: object) -> dict[str, object]:
    """Build a review thread on widget.py line 3 that starter opened, resolved when someone resolved it."""
    return {
        "__typename": "PullRequestReviewThread",
        "id": node_id,
        "isResolved": resolved_by is not None,
        "resolvedBy": {"login": resolved_by} if resolved_by else None,
        "path": "widget.py",
        "line": 3,
        "originalLine": 3,
        "pullRequest": parent(),
        "comments": {
            "nodes": [{"url": f"{PULL}#discussion_{node_id}", "body": "Rename this", "author": actor(starter)}]
        },
        **fields,
    }


def reaction(node_id: str, login: str, content: str = "THUMBS_UP", at: datetime = NOON) -> dict[str, object]:
    return {"id": node_id, "content": content, "createdAt": iso(at), "user": {"login": login}}


def my_comment(node_id: str, reactions: list[dict[str, object]], **fields: object) -> dict[str, object]:
    """Build a comment of yours on PR 7 with its reactions, as GitHub answers for its details."""
    return {
        "__typename": "IssueComment",
        "id": node_id,
        "url": f"{PULL}#issuecomment-{node_id}",
        "body": "Shipping this today",
        "reactions": {"nodes": reactions},
        "issue": None,
        "onPull": parent(),
        **fields,
    }


def counts(node_id: str, reactions: list[dict[str, object]]) -> dict[str, object]:
    """Boil a reacted-to thing down to the reaction counts a look sees."""
    tally = Counter(r["content"] for r in reactions)
    return {"id": node_id, "reactionGroups": [{"content": c, "reactors": {"totalCount": n}} for c, n in tally.items()]}


def happened(typename: str, node_id: str, login: str, at: datetime = NOON, **fields: object) -> dict[str, object]:
    return {"__typename": typename, "id": node_id, "createdAt": iso(at), "actor": actor(login), **fields}


def check(name: str, conclusion: str | None, *, workflow: str = "CI") -> dict[str, object]:
    return {
        "__typename": "CheckRun",
        "name": name,
        "status": "COMPLETED" if conclusion else "IN_PROGRESS",
        "conclusion": conclusion,
        "detailsUrl": f"https://github.com/{REPO}/runs/{name}",
        "checkSuite": {"workflowRun": {"workflow": {"name": workflow}}},
    }


def status(context: str, state: str) -> dict[str, object]:
    return {
        "__typename": "StatusContext",
        "context": context,
        "state": state,
        "targetUrl": f"https://ci.example/{context}",
    }


def pull(
    *, items: list[dict[str, object]] | None = None, checks: list[dict[str, object]] | None = None, **fields: object
) -> dict[str, object]:
    """Build the GraphQL answer for PR 7 on acme/app: open, by "me", head abc, with timeline items and checks."""
    return {
        "url": PULL,
        "number": 7,
        "title": "Add the widget",
        "state": "OPEN",
        "updatedAt": iso(NOON),
        "lastEditedAt": None,
        "editor": None,
        "author": actor("me"),
        "repository": {"nameWithOwner": REPO, "url": f"https://github.com/{REPO}"},
        "assignees": {"nodes": []},
        "viewerSubscription": "SUBSCRIBED",
        "isDraft": False,
        "headRefName": "add-widget",
        "baseRefName": "main",
        "headRefOid": "abc",
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "BLOCKED",
        "reviewDecision": "REVIEW_REQUIRED",
        "reviewRequests": {"nodes": []},
        "viewerReviews": {"totalCount": 0},
        "latestOpinionatedReviews": {"nodes": []},
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "oid": "abc",
                        "statusCheckRollup": {"state": "SUCCESS", "contexts": {"nodes": checks or []}},
                    }
                }
            ]
        },
        "timelineItems": page(items or []),
        **fields,
    }


def issue(*, items: list[dict[str, object]] | None = None, **fields: object) -> dict[str, object]:
    return {
        "url": ISSUE,
        "number": 3,
        "title": "The widget is slow",
        "state": "OPEN",
        "updatedAt": iso(NOON),
        "lastEditedAt": None,
        "editor": None,
        "author": actor("kim"),
        "repository": {"nameWithOwner": REPO, "url": f"https://github.com/{REPO}"},
        "assignees": {"nodes": []},
        "viewerSubscription": "UNSUBSCRIBED",
        "timelineItems": page(items or []),
        **fields,
    }

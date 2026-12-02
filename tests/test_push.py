import json
import logging
import threading

import httpx2
lazy import pytest

from github_slack_notifications.push import EVENT_TYPES, Push, Stream
from github_slack_notifications.state import Subscription
from tests.support import NOON, PULL, fake_github, minutes, respond

LATER = NOON + minutes(60 * 23)


def subscription(sub_id: str, *, expires_in_hours: float = 20) -> Subscription:
    return Subscription(
        id=sub_id,
        events_url=f"https://api.github.com/event-subscriptions/{sub_id}/events",
        expires_at=NOON + minutes(60 * expires_in_hours),
    )


class Recorder:
    def __init__(self) -> None:
        self.created: list[dict[str, object]] = []
        self.deleted: list[str] = []

    def subscriptions(self, request: httpx2.Request) -> httpx2.Response:
        assert request.headers["User-Agent"].startswith("GitHub CLI "), "the preview only answers GitHub's CLI"
        body = json.loads(request.content)
        self.created.append(body)
        sub_id = f"sub{len(self.created)}"
        return respond(
            {
                "id": sub_id,
                "events_url": f"https://api.github.com/event-subscriptions/{sub_id}/events",
                "expires_at": (NOON + minutes(60 * 24)).isoformat(),
            },
            status=201,
        )

    def delete(self, request: httpx2.Request) -> httpx2.Response:
        assert request.headers["User-Agent"].startswith("GitHub CLI ")
        self.deleted.append(request.url.path.rsplit("/", 1)[1])
        return httpx2.Response(204)


def quiet_stream(_: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(200, content=b"", headers={"Content-Type": "text/event-stream"})


def push_for(recorder: Recorder, *, refuse: str = "") -> Push:
    def create(request: httpx2.Request) -> httpx2.Response:
        if refuse:
            return respond({"message": refuse}, status=403 if "not enabled" in refuse else 422)
        return recorder.subscriptions(request)

    routes = {"/event-subscriptions": create, **{f"/event-subscriptions/sub{n}": recorder.delete for n in range(1, 9)}}
    gh = fake_github(routes)
    return Push(gh, "test-token", lambda _: None, enabled=True, transport=httpx2.MockTransport(quiet_stream))


def test_subscribes_to_every_pull_that_matters() -> None:
    recorder, subs = Recorder(), {}
    push = push_for(recorder)
    push.maintain({PULL}, subs, NOON)
    push.stop()
    assert recorder.created == [{"resource_url": PULL, "event_types": list(EVENT_TYPES)}]
    assert subs[PULL].id == "sub1"


def test_keeps_a_subscription_that_has_time_left() -> None:
    recorder, subs = Recorder(), {PULL: subscription("sub7")}
    push = push_for(recorder)
    push.maintain({PULL}, subs, NOON)
    push.stop()
    assert recorder.created == []


def test_renews_one_about_to_expire() -> None:
    recorder, subs = Recorder(), {PULL: subscription("sub7", expires_in_hours=0.5)}
    push = push_for(recorder)
    push.maintain({PULL}, subs, NOON)
    push.stop()
    assert recorder.deleted == ["sub7"]
    assert subs[PULL].id == "sub1"


def test_drops_ones_no_longer_wanted() -> None:
    recorder, subs = Recorder(), {PULL: subscription("sub7")}
    push_for(recorder).maintain(set(), subs, NOON)
    assert (recorder.deleted, subs) == (["sub7"], {})


def test_backs_off_when_github_refuses_a_subscription() -> None:
    recorder, subs = Recorder(), {}
    push = push_for(recorder, refuse="subscription limit reached")
    push.maintain({PULL}, subs, NOON)
    push.maintain({PULL}, subs, NOON + minutes(10))
    assert subs == {}


def test_turns_itself_off_where_subscriptions_arent_enabled(caplog: pytest.LogCaptureFixture) -> None:
    recorder, subs = Recorder(), {}
    push = push_for(recorder, refuse="Event subscriptions are not enabled for this account")
    with caplog.at_level(logging.INFO):
        push.maintain({PULL}, subs, NOON)
        push.maintain({PULL}, subs, NOON + minutes(120))
    assert subs == {}
    assert [r.levelname for r in caplog.records if r.name.endswith("push")] == ["INFO"]


def test_does_nothing_when_disabled() -> None:
    subs: dict[str, Subscription] = {}
    Push(fake_github({}), "t", lambda _: None, enabled=False).maintain({PULL}, subs, NOON)
    assert subs == {}


def test_a_stream_reports_each_event_and_each_reconnect() -> None:
    news: list[str] = []
    done = threading.Event()
    events = b': keepalive\n\nevent: com.github.pull_request.review.submitted.v1\ndata: {"data": {}}\n\ndata: {}\n\n'
    streams = iter([httpx2.Response(200, content=events), httpx2.Response(200, content=b": keepalive\n\n")])

    def handle(request: httpx2.Request) -> httpx2.Response:
        assert request.headers["Authorization"] == "Bearer test-token"
        assert request.headers["User-Agent"].startswith("GitHub CLI ")
        try:
            return next(streams)
        except StopIteration:
            done.set()
            return httpx2.Response(503)

    stream = Stream(
        PULL,
        "https://api.github.com/event-subscriptions/sub1/events",
        "test-token",
        news.append,
        transport=httpx2.MockTransport(handle),
    )
    stream.start()
    assert done.wait(10)
    stream.stop()
    stream.join(5)
    assert news == [PULL, PULL, PULL], "once per event, then once for reconnecting, but not for first connecting"

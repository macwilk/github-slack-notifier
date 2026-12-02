import json
import logging
import socket
import threading
import time

import httpx2
lazy import pytest

from github_slack_notifications.events import EventKind
from github_slack_notifications.push import PUSHED_BY, Push, Stream, event_types
from github_slack_notifications.state import Subscription
from tests.support import NOON, PULL, fake_github, minutes, respond

LATER = NOON + minutes(60 * 23)
EVERY_TYPE = list(PUSHED_BY)


def subscription(sub_id: str, *, expires_in_hours: float = 20, types: list[str] = EVERY_TYPE) -> Subscription:
    return Subscription(
        id=sub_id,
        events_url=f"https://api.github.com/event-subscriptions/{sub_id}/events",
        expires_at=NOON + minutes(60 * expires_in_hours),
        event_types=types,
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
    push.maintain({PULL: EVERY_TYPE}, subs, NOON)
    push.stop()
    assert recorder.created == [{"resource_url": PULL, "event_types": EVERY_TYPE}]
    assert (subs[PULL].id, subs[PULL].event_types) == ("sub1", EVERY_TYPE)


def test_keeps_a_subscription_that_has_time_left() -> None:
    recorder, subs = Recorder(), {PULL: subscription("sub7")}
    push = push_for(recorder)
    push.maintain({PULL: EVERY_TYPE}, subs, NOON)
    push.stop()
    assert recorder.created == []


def test_renews_one_about_to_expire() -> None:
    recorder, subs = Recorder(), {PULL: subscription("sub7", expires_in_hours=0.5)}
    push = push_for(recorder)
    push.maintain({PULL: EVERY_TYPE}, subs, NOON)
    push.stop()
    assert recorder.deleted == ["sub7"]
    assert subs[PULL].id == "sub1"


def test_subscribes_again_when_the_event_types_wanted_change() -> None:
    recorder, subs = Recorder(), {PULL: subscription("sub7")}
    push = push_for(recorder)
    reviews = ["com.github.pull_request.review.submitted.v1"]
    push.maintain({PULL: reviews}, subs, NOON)
    push.stop()
    assert (recorder.deleted, recorder.created) == (["sub7"], [{"resource_url": PULL, "event_types": reviews}])


def test_event_types_follow_the_kinds_wanted_and_whose_pull_request_it_is() -> None:
    everything = frozenset(EventKind)
    assert event_types(everything, yours=True) == EVERY_TYPE
    assert event_types(everything, yours=False) == [
        "com.github.pull_request.review.submitted.v1",
        "com.github.pull_request.state.changed.v1",
        "com.github.pull_request.head.changed.v1",
    ], "CI, conflicts and readiness are only told on your own"
    assert event_types(frozenset({EventKind.CI_FAILED}), yours=False) == []
    assert event_types(frozenset({EventKind.COMMENT}), yours=True) == [], "comments come from the sync alone"


def test_drops_ones_no_longer_wanted() -> None:
    recorder, subs = Recorder(), {PULL: subscription("sub7")}
    push_for(recorder).maintain({}, subs, NOON)
    assert (recorder.deleted, subs) == (["sub7"], {})


def test_backs_off_when_github_refuses_a_subscription() -> None:
    recorder, subs = Recorder(), {}
    push = push_for(recorder, refuse="subscription limit reached")
    push.maintain({PULL: EVERY_TYPE}, subs, NOON)
    push.maintain({PULL: EVERY_TYPE}, subs, NOON + minutes(10))
    assert subs == {}


def test_turns_itself_off_where_subscriptions_arent_enabled(caplog: pytest.LogCaptureFixture) -> None:
    recorder, subs = Recorder(), {}
    push = push_for(recorder, refuse="Event subscriptions are not enabled for this account")
    with caplog.at_level(logging.INFO):
        push.maintain({PULL: EVERY_TYPE}, subs, NOON)
        push.maintain({PULL: EVERY_TYPE}, subs, NOON + minutes(120))
    assert subs == {}
    assert [r.levelname for r in caplog.records if r.name.endswith("push")] == ["INFO"]


def test_does_nothing_when_disabled() -> None:
    subs: dict[str, Subscription] = {}
    Push(fake_github({}), "t", lambda _: None, enabled=False).maintain({PULL: EVERY_TYPE}, subs, NOON)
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


def test_stopping_a_stream_closes_its_connection_at_once() -> None:
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    released = threading.Event()

    def silent_stream() -> None:
        connection, _ = server.accept()
        connection.recv(4096)
        connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n")
        released.wait(10)
        connection.close()

    threading.Thread(target=silent_stream, daemon=True).start()
    stream = Stream(PULL, f"http://127.0.0.1:{server.getsockname()[1]}/events", "test-token", lambda _: None)
    stream.start()
    for _ in range(100):
        if stream._response is not None:
            break
        time.sleep(0.05)
    stream.stop()
    stream.join(2)
    released.set()
    assert not stream.is_alive(), "it would otherwise wait out the five-minute read timeout"

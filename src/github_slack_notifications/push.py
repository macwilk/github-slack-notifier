import logging
import socket
import threading
from contextlib import suppress
from datetime import datetime, timedelta
lazy from collections.abc import Callable

import httpx2

from github_slack_notifications.events import EventKind
from github_slack_notifications.github import API_URL, GitHub, GitHubError, GitHubUnavailableError
from github_slack_notifications.state import Subscription

logger = logging.getLogger(__name__)

# Each event type push offers, and the kinds it brings news of.
PUSHED_BY: dict[str, frozenset[EventKind]] = {
    "com.github.pull_request.review.submitted.v1": frozenset(
        {
            EventKind.APPROVED,
            EventKind.CHANGES_REQUESTED,
            EventKind.REVIEW_COMMENT,
            EventKind.REVIEW_REPLY,
            EventKind.MENTIONED,
        }
    ),
    "com.github.pull_request.state.changed.v1": frozenset(
        {
            EventKind.MERGED,
            EventKind.CLOSED,
            EventKind.REOPENED,
            EventKind.READY_FOR_REVIEW,
            EventKind.CONVERTED_TO_DRAFT,
        }
    ),
    "com.github.pull_request.head.changed.v1": frozenset(
        {
            EventKind.PUSHED,
            EventKind.COMMITTED,
            EventKind.FORCE_PUSHED,
            EventKind.CI_FAILED,
            EventKind.CI_RUNNING,
            EventKind.CI_PASSED,
        }
    ),
    "com.github.pull_request.merge_conflict.v1": frozenset({EventKind.MERGE_CONFLICT, EventKind.READY_TO_MERGE}),
    "com.github.pull_request.check_suite.status.changed.v1": frozenset(
        {EventKind.CI_FAILED, EventKind.CI_RUNNING, EventKind.CI_PASSED, EventKind.READY_TO_MERGE}
    ),
}
# With none of these wanted, push stays off.
PUSHED_KINDS = frozenset().union(*PUSHED_BY.values())
# Told only on your own pull requests, so not worth hearing about on ones you review.
YOURS_ONLY = frozenset(
    {
        EventKind.COMMITTED,
        EventKind.FORCE_PUSHED,
        EventKind.CI_FAILED,
        EventKind.CI_RUNNING,
        EventKind.CI_PASSED,
        EventKind.MERGE_CONFLICT,
        EventKind.READY_TO_MERGE,
    }
)
# Subscriptions last a day; replacing them an hour early keeps a stream open across the handover.
RENEW_BEFORE = timedelta(hours=1)
# How long to leave push off after GitHub refuses a subscription, for example at the account's limit.
REFUSED_BACKOFF = timedelta(hours=1)
RECONNECT_DELAYS = (1.0, 2.0, 5.0, 10.0, 30.0)
# Event subscriptions are a preview GitHub only serves to its own CLI.
# "We do not care." - Coach Michael Pettaway Tomlin
AS_GITHUB_CLI = {"User-Agent": "GitHub CLI 2.106.0"}
STREAM_READ_TIMEOUT = 300.0


def event_types(wanted: frozenset[EventKind], *, yours: bool) -> list[str]:
    """Pick the event types worth hearing on a pull request: ones bringing news of a wanted kind it can have."""
    kinds = wanted if yours else wanted - YOURS_ONLY
    return [event_type for event_type, brings in PUSHED_BY.items() if brings & kinds]


class Stream(threading.Thread):
    """Report a subscription's pull request whenever one of its events arrives, or one might have been missed."""

    def __init__(
        self,
        pull_url: str,
        events_url: str,
        token: str,
        on_news: Callable[[str], None],
        *,
        transport: httpx2.BaseTransport | None = None,
    ) -> None:
        super().__init__(name=f"push {pull_url}", daemon=True)
        self.pull_url = pull_url
        self.events_url = events_url
        self._token = token
        self._on_news = on_news
        self._transport = transport
        self._stopping = threading.Event()
        self._connected = False
        self._response: httpx2.Response | None = None

    def stop(self) -> None:
        self._stopping.set()
        # A read waits for data up to the read timeout, and closing the response doesn't wake it. Shutting the
        # socket down does, so the connection goes now.
        if (response := self._response) is not None:
            with suppress(KeyError, AttributeError, OSError):
                response.extensions["network_stream"].get_extra_info("socket").shutdown(socket.SHUT_RDWR)

    def run(self) -> None:
        failures = 0
        timeout = httpx2.Timeout(10, read=STREAM_READ_TIMEOUT)
        with httpx2.Client(transport=self._transport, timeout=timeout) as client:
            while not self._stopping.is_set():
                try:
                    self._listen(client)
                    failures = 0
                except (httpx2.HTTPError, GitHubError) as err:
                    logger.debug("push stream for %s dropped: %s", self.pull_url, err)
                    failures += 1
                self._stopping.wait(RECONNECT_DELAYS[min(failures, len(RECONNECT_DELAYS) - 1)])

    def _listen(self, client: httpx2.Client) -> None:
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "text/event-stream", **AS_GITHUB_CLI}
        with client.stream("GET", self.events_url, headers=headers) as response:
            self._response = response
            if response.is_error:
                msg = f"{response.status_code} {response.reason_phrase}"
                raise GitHubError(msg)
            if self._connected:
                # Nothing is replayed after a reconnect, so whatever happened in between has to be looked up. The
                # first connection follows a sync, so there's nothing to look up.
                self._on_news(self.pull_url)
            else:
                logger.info("push stream open for %s", self.pull_url)
                self._connected = True
            for line in response.iter_lines():
                if self._stopping.is_set():
                    return
                if line.startswith("data:"):
                    self._on_news(self.pull_url)


class Push:
    """Keep event subscriptions on the pull requests that matter, and report each one that has news."""

    def __init__(
        self,
        gh: GitHub,
        token: str,
        on_news: Callable[[str], None],
        *,
        enabled: bool,
        transport: httpx2.BaseTransport | None = None,
    ) -> None:
        self._gh = gh
        self._token = token
        self._on_news = on_news
        self._enabled = enabled
        self._transport = transport
        self._streams: dict[str, Stream] = {}
        self._refused_until: datetime | None = None

    def maintain(self, wanted: dict[str, list[str]], subscriptions: dict[str, Subscription], now: datetime) -> None:
        """Subscribe to the wanted pull requests for their event types, renew expiring ones and drop the rest."""
        if not self._enabled:
            return
        for url in set(subscriptions) - set(wanted):
            self._drop(url, subscriptions)
        if self._refused_until and now < self._refused_until:
            return
        for url, event_types in sorted(wanted.items()):
            current = subscriptions.get(url)
            stale = current is not None and current.event_types != event_types
            if current is None or stale or current.expires_at - now < RENEW_BEFORE:
                if current is not None:
                    self._drop(url, subscriptions)
                try:
                    subscriptions[url] = self._subscribe(url, event_types)
                    logger.info("listening for pushed events on %s", url)
                except GitHubUnavailableError:
                    raise
                except GitHubError as err:
                    self._refused(err, now)
                    return
            self._listen(url, subscriptions[url])

    def _refused(self, err: GitHubError, now: datetime) -> None:
        if "not enabled" in str(err).lower():
            logger.info("event subscriptions aren't enabled for this account, so everything comes from the sync loop")
            self._enabled = False
            return
        logger.warning("push is off for an hour, GitHub refused a subscription: %s", err)
        self._refused_until = now + REFUSED_BACKOFF

    def stop(self) -> None:
        for stream in self._streams.values():
            stream.stop()

    def _subscribe(self, url: str, event_types: list[str]) -> Subscription:
        response = self._gh.request(
            "POST",
            f"{API_URL}/event-subscriptions",
            headers=AS_GITHUB_CLI,
            json={"resource_url": url, "event_types": list(event_types)},
        )
        return Subscription.model_validate_json(response.content).model_copy(update={"event_types": event_types})

    def _listen(self, url: str, subscription: Subscription) -> None:
        stream = self._streams.get(url)
        if stream is not None and stream.is_alive() and stream.events_url == subscription.events_url:
            return
        if stream is not None:
            stream.stop()
        self._streams[url] = Stream(url, subscription.events_url, self._token, self._on_news, transport=self._transport)
        self._streams[url].start()

    def _drop(self, url: str, subscriptions: dict[str, Subscription]) -> None:
        if (stream := self._streams.pop(url, None)) is not None:
            stream.stop()
        subscription = subscriptions.pop(url)
        logger.info("stopped listening on %s", url)
        try:
            self._gh.request("DELETE", f"{API_URL}/event-subscriptions/{subscription.id}", headers=AS_GITHUB_CLI)
        except GitHubError as err:
            # It expires on its own within a day either way.
            logger.info("couldn't delete the subscription for %s: %s", url, err)

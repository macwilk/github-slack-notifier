lazy from pathlib import Path

import pytest

from github_slack_notifications.events import Event, EventKind, Link
from github_slack_notifications.state import State, StateError, ThreadState
from tests.support import NOON, PULL, minutes


def test_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    event = Event(
        id="c1",
        kind=EventKind.COMMENT,
        at=NOON,
        url=PULL,
        repo=Link(url="r", text="r"),
        subject=Link(url=PULL, text="#7"),
    )
    state = State(
        bootstrapped=True,
        threads={PULL: ThreadState(kind="PullRequest", cursor=NOON, seen_at=NOON, slack_ts="1.0")},
        outbox=[event],
        delivered={"c1": NOON},
    )
    state.save(path)
    assert State.load(path) == state
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


def test_starts_empty_without_a_file(tmp_path: Path) -> None:
    assert State.load(tmp_path / "state.json") == State()


def test_an_older_state_file_starts_over_quietly(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text('{"polled_at": "2026-06-01T12:00:00Z", "handled": {}, "posted": {}}')
    assert not State.load(path).bootstrapped


def test_names_a_corrupt_file(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text("{")
    with pytest.raises(StateError, match="delete it to start over"):
        State.load(path)


def test_forgets_old_deliveries() -> None:
    state = State(delivered={"old": NOON - minutes(60 * 24 * 15), "new": NOON})
    state.forget_old(NOON)
    assert list(state.delivered) == ["new"]

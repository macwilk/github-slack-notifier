lazy from pathlib import Path

import pytest

from github_slack_notifications.state import State, StateError
from tests.support import NOON


def test_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    state = State(polled_at=NOON, last_modified="then", handled={"1": NOON}, posted={"ci:x": "ci_failed"})
    state.save(path)
    assert State.load(path) == state
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


def test_starts_empty_without_a_file(tmp_path: Path) -> None:
    assert State.load(tmp_path / "state.json") == State()


def test_names_a_corrupt_file(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text("{")
    with pytest.raises(StateError, match="delete it to start over"):
        State.load(path)

import os
from datetime import datetime
from typing import Self
lazy from pathlib import Path

from pydantic import BaseModel, Field, ValidationError


class StateError(Exception):
    pass


class State(BaseModel):
    # GitHub's clock at the last successful poll, which the next poll asks for updates since.
    polled_at: datetime | None = None
    last_modified: str = ""
    # The updated_at of each notification already handled, since polls overlap.
    handled: dict[str, datetime] = Field(default_factory=dict)
    # The state last posted for each event group.
    posted: dict[str, str] = Field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> Self:
        try:
            return cls.model_validate_json(path.read_bytes())
        except FileNotFoundError:
            return cls()
        except ValidationError as err:
            msg = f"{path} is unreadable, delete it to start over: {err}"
            raise StateError(msg) from err

    def save(self, path: Path) -> None:
        """Replace the file in one step, flushed to disk first, so a crash can't leave it half written."""
        partial = path.with_name(f"{path.name}.partial")
        with partial.open("wb") as f:
            f.write(self.model_dump_json(indent=2).encode())
            f.flush()
            os.fsync(f.fileno())
        partial.replace(path)

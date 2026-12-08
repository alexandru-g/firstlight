"""State shared by CLI commands, and error handling that maps to exit codes."""

from __future__ import annotations

import functools
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import typer
from rich.markup import escape
from ruamel.yaml.comments import CommentedMap

from firstlight.config import Config, ConfigStore
from firstlight.errors import ConfigError, FirstlightError
from firstlight.local import DefaultConnector
from firstlight.output import err, error, warn
from firstlight.paths import default_config_path
from firstlight.ssh import Connector
from firstlight.state import StateDB


@dataclass
class CliState:
    config_path: Path | None = None
    # Overridable in tests; defaults to real SSH.
    connector_factory: Callable[[], Connector] = DefaultConnector

    @property
    def store(self) -> ConfigStore:
        return ConfigStore(self.config_path or default_config_path())

    def connector(self) -> Connector:
        return self.connector_factory()


STATE = CliState()


def open_state(required: bool = False) -> StateDB | None:
    """Open the state DB. History is best-effort for status/run: warn and carry on."""
    try:
        return StateDB()
    except (sqlite3.Error, OSError, RuntimeError) as e:
        if required:
            raise FirstlightError(f"cannot open state database: {e}") from None
        warn(f"state database unavailable, not recording history: {e}")
        return None


def load_config() -> Config:
    return STATE.store.load()


@contextmanager
def editing() -> Iterator[CommentedMap]:
    """Yield the round-trip document; validate and save it if the block succeeds."""
    store = STATE.store
    doc = store.load_raw()
    yield doc
    store.save(doc)


def guarded[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    """Turn FirstlightError into a clean message and the right exit code."""

    @functools.wraps(fn)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> Any:
        try:
            return fn(*args, **kwargs)
        except ConfigError as e:
            where = f" in {e.source}" if e.source else ""
            error(f"invalid config{where}")
            for problem in e.problems:
                err.print(f"  - {escape(problem)}", soft_wrap=True)
            raise typer.Exit(e.exit_code) from None
        except FirstlightError as e:
            error(escape(str(e)))
            raise typer.Exit(e.exit_code) from None

    return wrapper

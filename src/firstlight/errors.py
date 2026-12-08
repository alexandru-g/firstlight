"""Exception types and process exit codes."""

from __future__ import annotations

from enum import IntEnum


class ExitCode(IntEnum):
    """Process exit codes. `fl status` and `fl run` are meant to be scriptable."""

    READY = 0
    FAILED = 1  # a job's run (or its re-check) failed
    USAGE = 2  # bad arguments or invalid config
    PARTIAL = 3  # some jobs satisfied, some not
    PENDING = 4  # no job satisfied yet
    OFFLINE = 5  # machine unreachable


class FirstlightError(Exception):
    """Base class for errors reported to the user without a traceback."""

    exit_code: int = ExitCode.FAILED


class UsageError(FirstlightError):
    exit_code = ExitCode.USAGE


class ConfigError(FirstlightError):
    """The config file is invalid. Carries every problem found, not just the first."""

    exit_code = ExitCode.USAGE

    def __init__(self, problems: list[str], source: str | None = None) -> None:
        self.problems = problems
        self.source = source
        where = f" in {source}" if source else ""
        head = f"invalid config{where} ({len(problems)} problem{'s' if len(problems) != 1 else ''})"
        super().__init__(head + "".join(f"\n  - {p}" for p in problems))

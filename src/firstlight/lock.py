"""Per-machine advisory locks so `fl run`, `fl wake` and `fl watch` never run jobs concurrently."""

from __future__ import annotations

import fcntl
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from firstlight.errors import FirstlightError
from firstlight.paths import state_dir


class LockedError(FirstlightError):
    pass


def lock_path(machine: str) -> Path:
    return state_dir() / "locks" / f"{machine}.lock"


@contextmanager
def machine_lock(machine: str, wait: float = 0.0) -> Iterator[None]:
    """Hold an exclusive lock for `machine`; raise LockedError if it stays busy for `wait` s."""
    path = lock_path(machine)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LockedError(
                        f"{machine} is busy: another fl run/wake/watch is working on it"
                    ) from None
                time.sleep(0.2)
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        yield
    finally:
        os.close(fd)  # closing releases the flock

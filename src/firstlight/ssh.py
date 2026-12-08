"""Remote execution over SSH.

The engine talks to an `Executor` (one connection to one machine) obtained from
a `Connector`. `AsyncSSHConnector` is the real implementation; tests use fakes.

Every command runs as ``exec sh -c '<cmd>'`` so the target user's login shell
does not change semantics. When the target has `timeout(1)`, the command is
also bounded remotely, so a hung job doesn't outlive the client-side timeout.
"""

from __future__ import annotations

import contextlib
import os
import shlex
import time
import warnings
from dataclasses import dataclass
from typing import Protocol

with warnings.catch_warnings():
    # asyncssh still references DSA types; cryptography warns about that on import.
    warnings.filterwarnings("ignore", message=".*DSA is deprecated.*")
    import asyncssh

from firstlight.config import Machine, Settings
from firstlight.errors import ExitCode, FirstlightError

REMOTE_KILL_GRACE = 5  # seconds between TERM and KILL for remote timeout(1)
CLIENT_GRACE = 10  # extra seconds the client waits beyond the remote timeout


class SSHError(FirstlightError):
    """The machine could not be reached or talked to."""

    exit_code = ExitCode.OFFLINE


class Unreachable(SSHError):
    pass


class HostKeyError(SSHError):
    pass


class AuthError(SSHError):
    pass


class ConnectionLostError(SSHError):
    pass


@dataclass(frozen=True)
class ExecResult:
    exit_code: int | None  # None if timed out or killed by a signal
    stdout: str = ""
    stderr: str = ""
    duration: float = 0.0
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

    def describe(self) -> str:
        if self.timed_out:
            return f"timed out after {self.duration:.0f}s"
        if self.exit_code is None:
            return "killed by a signal"
        return f"exit {self.exit_code}"


class Executor(Protocol):
    async def exec(self, command: str, *, stdin: str | None = None, timeout: float) -> ExecResult:
        """Run a shell command. Must not raise for non-zero exits or timeouts."""
        ...

    async def close(self) -> None: ...


class Connector(Protocol):
    async def connect(self, machine: Machine, settings: Settings) -> Executor:
        """Open a connection; raise an `SSHError` subclass if that is not possible."""
        ...


def wrap_command(command: str, shell: str = "sh", timeout: float | None = None) -> str:
    """Build the remote command line. The user's command is only ever an argument to `-c`."""
    inner = f"exec {shlex.quote(shell)} -c {shlex.quote(command)}"
    if timeout is None:
        return f"exec sh -c {shlex.quote(inner)}"
    secs = max(1, int(timeout + 0.999))
    bounded = (
        f"exec timeout -k {REMOTE_KILL_GRACE} {secs} {shlex.quote(shell)} -c {shlex.quote(command)}"
    )
    # Probe with the exact flags we use: some BusyBox builds lack `timeout -k`.
    probe = f"timeout -k {REMOTE_KILL_GRACE} 5 true >/dev/null 2>&1"
    script = f"if {probe}; then {bounded}; else {inner}; fi"
    return f"exec sh -c {shlex.quote(script)}"


class AsyncSSHExecutor:
    def __init__(self, conn: asyncssh.SSHClientConnection, machine: Machine) -> None:
        self._conn = conn
        self._machine = machine

    async def exec(self, command: str, *, stdin: str | None = None, timeout: float) -> ExecResult:
        remote = wrap_command(command, self._machine.shell, timeout)
        started = time.monotonic()
        try:
            proc = await self._conn.create_process(
                remote, input=stdin, stdin=asyncssh.DEVNULL if stdin is None else asyncssh.PIPE
            )
            try:
                res = await proc.wait(timeout=timeout + CLIENT_GRACE)
            except asyncssh.TimeoutError as e:
                proc.close()
                return ExecResult(
                    None,
                    _text(e.stdout),
                    _text(e.stderr),
                    time.monotonic() - started,
                    timed_out=True,
                )
        except (OSError, asyncssh.Error) as e:
            raise ConnectionLostError(f"{self._machine.name}: connection lost: {e}") from None
        duration = time.monotonic() - started
        code = res.exit_status if res.exit_status is not None and res.exit_status >= 0 else None
        # GNU timeout(1) exits 124 when it stops the command; BusyBox's dies by the signal
        # itself (exit_status -1, or 128+N via a shell). Either way, after the deadline.
        timed_out = duration >= timeout and code in (None, 124, 137, 143)
        return ExecResult(
            None if timed_out else code,
            _text(res.stdout),
            _text(res.stderr),
            duration,
            timed_out=timed_out,
        )

    async def close(self) -> None:
        self._conn.close()
        with contextlib.suppress(OSError, asyncssh.Error):
            await self._conn.wait_closed()


def _text(v: object) -> str:
    if v is None:
        return ""
    if isinstance(v, bytes):
        return v.decode("utf-8", "replace")
    return str(v)


class AsyncSSHConnector:
    """Connects with OpenSSH semantics: ~/.ssh/config, the agent, and strict known_hosts."""

    def __init__(self, known_hosts: str | None = None, ssh_config: list[str] | None = None) -> None:
        # None means asyncssh's defaults (~/.ssh/known_hosts, ~/.ssh/config); tests pass paths.
        self._known_hosts = known_hosts
        self._ssh_config = ssh_config

    async def connect(self, machine: Machine, settings: Settings) -> Executor:
        kwargs: dict[str, object] = {
            "username": machine.user,
            "connect_timeout": settings.connect_timeout,
            "login_timeout": settings.connect_timeout * 2,
            "keepalive_interval": 15,
            "keepalive_count_max": 3,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if machine.port is not None:
            kwargs["port"] = machine.port
        if machine.identity is not None:
            # expanduser only reads $HOME/passwd, no real I/O
            kwargs["client_keys"] = [os.path.expanduser(machine.identity)]  # noqa: ASYNC240
        if self._known_hosts is not None:
            kwargs["known_hosts"] = self._known_hosts
        if self._ssh_config is not None:
            kwargs["config"] = self._ssh_config
        target = f"{machine.user}@{machine.host}"
        try:
            conn = await asyncssh.connect(machine.host, **kwargs)  # type: ignore[arg-type]
        except asyncssh.HostKeyNotVerifiable as e:
            raise HostKeyError(
                f"{machine.name}: host key for {machine.host} could not be verified ({e.reason}). "
                f"If this is a new host, run `ssh {target}` once to check and record its key."
            ) from None
        except asyncssh.PermissionDenied:
            raise AuthError(
                f"{machine.name}: permission denied for {target} (check the key / ssh-agent)"
            ) from None
        except TimeoutError:
            raise Unreachable(
                f"{machine.name}: connection to {machine.host} timed out "
                f"after {settings.connect_timeout:g}s"
            ) from None
        except (OSError, asyncssh.Error) as e:
            detail = getattr(e, "reason", None) or getattr(e, "strerror", None) or str(e)
            raise Unreachable(
                f"{machine.name}: cannot connect to {machine.host}: {detail}"
            ) from None
        return AsyncSSHExecutor(conn, machine)

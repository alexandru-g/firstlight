"""Local transport: run a machine's jobs on this host, without SSH.

For a machine with `local: true` (typically the controller itself). Semantics
match the SSH executor: `sh -c` wrapping, remote-style `timeout(1)` plus a
client-side timeout, secrets on stdin only, output captured for redaction.

Jobs run as the user running `fl`, with a *clean* environment, like a fresh SSH
session. Otherwise every local job would inherit the daemon's environment,
including any tokens it holds for `env:` secrets or notifiers.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import time

from firstlight.config import Machine, Settings
from firstlight.ssh import CLIENT_GRACE, AsyncSSHConnector, Connector, ExecResult, wrap_command

# Passed through to local jobs; everything else is dropped.
ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "LANG",
    "LANGUAGE",
    "TZ",
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",  # systemctl --user, udisksctl
    "DOCKER_HOST",
    "DOCKER_CONFIG",
    "SSH_AUTH_SOCK",
)
DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def job_environment(source: dict[str, str] | None = None) -> dict[str, str]:
    src = dict(os.environ if source is None else source)
    env = {k: v for k, v in src.items() if k in ENV_ALLOWLIST or k.startswith("LC_")}
    env.setdefault("PATH", DEFAULT_PATH)
    return env


class LocalExecutor:
    def __init__(self, machine: Machine, env: dict[str, str] | None = None) -> None:
        self._machine = machine
        self._env = job_environment(env)

    async def exec(self, command: str, *, stdin: str | None = None, timeout: float) -> ExecResult:
        argv = ["sh", "-c", wrap_command(command, self._machine.shell, timeout)]
        started = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._env,
            cwd=self._env.get("HOME", "/"),
            start_new_session=True,  # own process group, so a timeout kills its children too
        )
        data = stdin.encode() if stdin is not None else None
        try:
            out, err = await asyncio.wait_for(proc.communicate(data), timeout + CLIENT_GRACE)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            out, err = await proc.communicate()
            return ExecResult(
                None, _text(out), _text(err), time.monotonic() - started, timed_out=True
            )
        duration = time.monotonic() - started
        rc = proc.returncode
        code = rc if rc is not None and rc >= 0 else None
        timed_out = duration >= timeout and code in (None, 124, 137, 143)
        return ExecResult(
            None if timed_out else code, _text(out), _text(err), duration, timed_out=timed_out
        )

    async def close(self) -> None:
        pass


def _text(b: bytes | None) -> str:
    return b.decode("utf-8", "replace") if b else ""


class DefaultConnector:
    """SSH for remote machines, a local subprocess for `local: true` machines."""

    def __init__(self, ssh: Connector | None = None) -> None:
        self._ssh = ssh or AsyncSSHConnector()

    async def connect(self, machine: Machine, settings: Settings) -> LocalExecutor:
        if machine.local:
            return LocalExecutor(machine)
        return await self._ssh.connect(machine, settings)  # type: ignore[return-value]

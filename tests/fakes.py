"""A scripted fake target host and SSH connector for engine and CLI tests.

Commands are tiny shell-like words, interpreted against a set of flags:

    test <flag>            exit 0 if flag is set
    set <flag>             set flag, exit 0
    set-if-stdin <flag> V  set flag only if stdin == V + "\\n"
    fail                   exit 1, stderr "boom"
    noisy-fail <flag>      set flag, but exit 2
    echo-stdin             print stdin to stdout and stderr, exit 1
    hang                   time out
    drop                   connection is lost
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field

from firstlight.config import Machine, Settings
from firstlight.engine import PROBE_COMMAND
from firstlight.ssh import ConnectionLostError, ExecResult, Unreachable


@dataclass
class FakeHost:
    boot_id: str = "11111111-2222-3333-4444-555555555555"
    uptime: float = 4000.0
    reachable: bool = True
    flags: set[str] = field(default_factory=set)
    calls: list[tuple[str, str | None]] = field(default_factory=list)
    connects: int = 0

    def reboot(self, boot_id: str) -> None:
        self.boot_id = boot_id
        self.uptime = 30.0
        self.flags.clear()

    def run_commands(self) -> list[str]:
        """Commands that were not checks/probes (the ones that change things)."""
        return [c for c, _ in self.calls if not c.startswith("test ") and c != PROBE_COMMAND]

    def exec(self, command: str, stdin: str | None, timeout: float) -> ExecResult:
        self.calls.append((command, stdin))
        if command == PROBE_COMMAND:
            return ExecResult(0, f"{self.boot_id}\n{self.uptime:.2f} 1234.00\n")
        if command.startswith("mac="):  # wake-on-LAN relay script
            return ExecResult(0)
        word, *args = shlex.split(command)
        if word == "test":
            return ExecResult(0 if args[0] in self.flags else 1)
        if word == "set":
            self.flags.add(args[0])
            return ExecResult(0)
        if word == "set-if-stdin":
            if stdin == args[1] + "\n":
                self.flags.add(args[0])
                return ExecResult(0)
            return ExecResult(1, "", "wrong key")
        if word == "fail":
            return ExecResult(1, "", "boom")
        if word == "noisy-fail":
            self.flags.add(args[0])
            return ExecResult(2, "", "already done?")
        if word == "echo-stdin":
            return ExecResult(1, f"got: {stdin}", f"err: {stdin}")
        if word == "hang":
            return ExecResult(None, "", "", timeout, timed_out=True)
        if word == "drop":
            raise ConnectionLostError("lab: connection lost: reset")
        raise AssertionError(f"fake host: unknown command {command!r}")


class FakeExecutor:
    def __init__(self, host: FakeHost) -> None:
        self.host = host
        self.closed = False

    async def exec(self, command: str, *, stdin: str | None = None, timeout: float) -> ExecResult:
        assert not self.closed
        return self.host.exec(command, stdin, timeout)

    async def close(self) -> None:
        self.closed = True


class FakeConnector:
    def __init__(self, hosts: dict[str, FakeHost]) -> None:
        self.hosts = hosts

    async def connect(self, machine: Machine, settings: Settings) -> FakeExecutor:
        host = self.hosts[machine.name]
        if not host.reachable:
            raise Unreachable(f"{machine.name}: cannot connect to {machine.host}: no route")
        host.connects += 1
        return FakeExecutor(host)

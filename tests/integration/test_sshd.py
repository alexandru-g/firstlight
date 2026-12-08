"""Optional end-to-end tests against a real sshd in a container.

Run with:  FL_INTEGRATION=1 uv run pytest -m integration
Needs a working `docker` (or set FL_DOCKER=podman).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import socket
import subprocess
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from firstlight.config import Settings, parse_config
from firstlight.engine import Engine, JobStatus, MachineState, RunOptions
from firstlight.secrets import SecretResolver
from firstlight.ssh import AsyncSSHConnector, HostKeyError, Unreachable, asyncssh

DOCKER = os.environ.get("FL_DOCKER", "docker")
IMAGE = "firstlight-test-sshd"
HERE = Path(__file__).parent

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("FL_INTEGRATION") != "1", reason="set FL_INTEGRATION=1 to run"
    ),
    pytest.mark.skipif(shutil.which(DOCKER) is None, reason=f"{DOCKER} not installed"),
]


@dataclass
class Sshd:
    port: int
    key_path: Path
    known_hosts: Path
    ssh_config: Path
    container: str

    def exec(self, *cmd: str) -> str:
        return subprocess.run(
            [DOCKER, "exec", self.container, *cmd], capture_output=True, text=True, check=False
        ).stdout

    def connector(self, known_hosts: Path | None = None) -> AsyncSSHConnector:
        return AsyncSSHConnector(
            known_hosts=str(known_hosts or self.known_hosts), ssh_config=[str(self.ssh_config)]
        )


def _docker(*args: str) -> str:
    return subprocess.run(
        [DOCKER, *args], capture_output=True, text=True, check=True, timeout=300
    ).stdout.strip()


@pytest.fixture(scope="module")
def sshd(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Sshd]:
    tmp = tmp_path_factory.mktemp("sshd")
    key = asyncssh.generate_private_key("ssh-ed25519")
    key_path = tmp / "id_ed25519"
    key.write_private_key(str(key_path))
    key_path.chmod(0o600)
    pub = key.export_public_key().decode().strip()
    ssh_config = tmp / "ssh_config"
    ssh_config.write_text("")

    _docker("build", "-q", "-t", IMAGE, str(HERE))
    name = f"fl-sshd-{uuid.uuid4().hex[:8]}"
    _docker(
        "run", "-d", "--rm", "--name", name, "-e", f"AUTHORIZED_KEY={pub}",
        "-p", "127.0.0.1::22", IMAGE,
    )  # fmt: skip
    try:
        port = int(_docker("port", name, "22/tcp").splitlines()[0].rsplit(":", 1)[1])
        deadline = time.monotonic() + 30
        host_key = ""
        while time.monotonic() < deadline:
            host_key = subprocess.run(
                [DOCKER, "exec", name, "cat", "/etc/ssh/ssh_host_ed25519_key.pub"],
                capture_output=True, text=True, check=False,
            ).stdout.strip()  # fmt: skip
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1) as s:
                    if host_key and s.recv(4).startswith(b"SSH-"):
                        break
            except OSError:
                pass
            time.sleep(0.5)
        else:
            pytest.fail("sshd container did not come up")
        known_hosts = tmp / "known_hosts"
        key_type, key_b64 = host_key.split()[:2]
        known_hosts.write_text(f"[127.0.0.1]:{port} {key_type} {key_b64}\n")
        yield Sshd(port, key_path, known_hosts, ssh_config, name)
    finally:
        subprocess.run([DOCKER, "rm", "-f", name], capture_output=True, check=False)


@pytest.fixture(autouse=True)
def no_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    # Don't let the developer's ssh-agent keys exhaust the server's MaxAuthTries.
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)


SECRET = "integration-s3cret-value"


def _machine(sshd: Sshd, jobs: list[dict]):
    raw = {
        "machines": {
            "box": {
                "host": "127.0.0.1",
                "port": sshd.port,
                "user": "root",
                "identity": str(sshd.key_path),
                "jobs": jobs,
            }
        }
    }
    return parse_config(raw).machine("box")


def _engine(sshd: Sshd, **settings) -> Engine:
    resolver = SecretResolver(interactive=False, env={"FL_IT_KEY": SECRET})
    return Engine(sshd.connector(), Settings(**settings), resolver)


async def test_bootstrap_with_secret_over_stdin(sshd: Sshd):
    sshd.exec("rm", "-f", "/tmp/unlocked", "/tmp/mounted")
    m = _machine(
        sshd,
        [
            {
                "name": "unlock",
                "check": "test -e /tmp/unlocked",
                # the secret must arrive on stdin, exactly
                "run": f'read -r key; [ "$key" = "{SECRET}" ] && touch /tmp/unlocked',
                "secret": "env:FL_IT_KEY",
                "mode": "manual",
            },
            {
                "name": "mount",
                "after": ["unlock"],
                "check": "test -e /tmp/mounted",
                "run": "touch /tmp/mounted",
            },
        ],
    )
    eng = _engine(sshd)
    status = await eng.status(m)
    assert status.state is MachineState.PENDING
    assert len(status.probe.boot_id) == 36

    report = await eng.run(m, RunOptions(include_manual=True))
    assert [j.status for j in report.jobs] == [JobStatus.RAN, JobStatus.RAN]
    assert report.state is MachineState.READY

    again = await eng.run(m, RunOptions(include_manual=True))
    assert [j.status for j in again.jobs] == [JobStatus.OK, JobStatus.OK]


async def test_secret_redacted_from_remote_output(sshd: Sshd):
    m = _machine(
        sshd,
        [
            {
                "name": "leaky",
                "check": "false",
                "run": 'read -r k; echo "stdout:$k"; echo "stderr:$k" >&2; exit 1',
                "secret": "env:FL_IT_KEY",
            }
        ],
    )
    report = await _engine(sshd).run(m, RunOptions())
    out = report.jobs[0]
    assert out.status is JobStatus.FAILED
    assert out.run.stdout.strip() == "stdout:***"
    assert out.run.stderr.strip() == "stderr:***"


async def test_job_timeout_kills_remote_command(sshd: Sshd):
    m = _machine(sshd, [{"name": "slow", "check": "false", "run": "sleep 300", "timeout": 2}])
    started = time.monotonic()
    report = await _engine(sshd).run(m, RunOptions())
    assert report.jobs[0].status is JobStatus.FAILED
    assert "timed out" in report.jobs[0].reason
    assert time.monotonic() - started < 15
    await asyncio.sleep(1)
    assert "sleep 300" not in sshd.exec("ps", "-o", "args")


async def test_unknown_host_key_is_rejected(sshd: Sshd, tmp_path: Path):
    empty = tmp_path / "known_hosts"
    empty.write_text("")
    m = _machine(sshd, [])
    with pytest.raises(HostKeyError, match=re.escape("run `ssh root@127.0.0.1` once")):
        await sshd.connector(known_hosts=empty).connect(m, Settings())


async def test_closed_port_is_unreachable(sshd: Sshd):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        free_port = s.getsockname()[1]
    raw = {"machines": {"x": {"host": "127.0.0.1", "port": free_port, "user": "root"}}}
    m = parse_config(raw).machine("x")
    with pytest.raises(Unreachable):
        await sshd.connector().connect(m, Settings(connect_timeout=3))


async def test_watch_cycle_over_real_ssh(sshd: Sshd, tmp_path: Path):
    import httpx

    from firstlight.config import ConfigStore
    from firstlight.state import StateDB
    from firstlight.watch import Watcher

    sshd.exec("rm", "-f", "/tmp/watch-auto")
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        f"""\
notifiers:
  - type: webhook
    url: https://hooks.example/fl
machines:
  box:
    host: 127.0.0.1
    port: {sshd.port}
    user: root
    identity: {sshd.key_path}
    jobs:
      - name: auto
        check: test -e /tmp/watch-auto
        run: touch /tmp/watch-auto
"""
    )
    sent = []

    def hook(request: httpx.Request) -> httpx.Response:
        sent.append(request.read())
        return httpx.Response(204)

    with StateDB(tmp_path / "state.db") as db:
        # Containers report the host kernel's boot_id/uptime, so a first sighting may count
        # as an old, quiet boot. Seed a previous boot so the daemon sees a real boot change.
        db.conn.execute(
            "INSERT INTO machine_state (machine, boot_id, reachable, state, updated_at)"
            " VALUES ('box', 'previous-boot-id', 1, 'ready', 0)"
        )
        watcher = Watcher(
            cfg,
            ConfigStore(cfg).load,
            sshd.connector(),
            db,
            http=httpx.AsyncClient(transport=httpx.MockTransport(hook)),
        )
        report = await watcher.cycle(watcher.config.machine("box"))
        await watcher.aclose()
        assert report.state is MachineState.READY
        assert [j.status for j in report.jobs] == [JobStatus.RAN]
        assert db.runs("box")[0].trigger == "watch"
    events = [json.loads(b)["event"] for b in sent]
    assert events == ["new_boot", "ready"]

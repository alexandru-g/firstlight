"""Local transport: these tests really run commands on this host (no SSH)."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from firstlight.cli.app import app
from firstlight.config import Settings, parse_config
from firstlight.engine import Engine, JobStatus, MachineState, RunOptions
from firstlight.errors import ConfigError
from firstlight.local import DefaultConnector, LocalExecutor, job_environment
from firstlight.secrets import SecretResolver

SECRET = "local-s3cret-value"


def local_machine(tmp: Path, *jobs: dict):
    raw = {"machines": {"pc": {"local": True, "jobs": list(jobs)}}}
    return parse_config(raw).machine("pc")


async def test_executor_basics(tmp_path: Path):
    ex = LocalExecutor(local_machine(tmp_path))
    res = await ex.exec("echo out; echo err >&2; exit 3", timeout=10)
    assert (res.exit_code, res.stdout, res.stderr) == (3, "out\n", "err\n")
    res = await ex.exec("cat", stdin="piped\n", timeout=10)
    assert res.ok and res.stdout == "piped\n"


async def test_executor_timeout_kills_process_group(tmp_path: Path):
    marker = tmp_path / "survived"
    ex = LocalExecutor(local_machine(tmp_path))
    started = time.monotonic()
    res = await ex.exec(f"(sleep 3; touch {marker}) & sleep 30", timeout=1)
    assert res.timed_out and res.exit_code is None
    assert time.monotonic() - started < 15
    await asyncio.sleep(3.5)
    assert not marker.exists()  # the background child was killed too


def test_job_environment_is_clean():
    env = job_environment(
        {"PATH": "/bin", "HOME": "/h", "LC_ALL": "C", "NTFY_TOKEN": "t", "OP_SESSION_x": "s"}
    )
    assert env == {"PATH": "/bin", "HOME": "/h", "LC_ALL": "C"}
    assert "PATH" in job_environment({})


async def test_local_bootstrap_with_secret(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("FL_LOCAL_KEY", SECRET)
    unlocked, started = tmp_path / "unlocked", tmp_path / "started"
    m = local_machine(
        tmp_path,
        {
            "name": "unlock",
            "check": f"test -e {unlocked}",
            "run": f'read -r k; [ "$k" = "{SECRET}" ] && touch {unlocked}',
            "secret": "env:FL_LOCAL_KEY",
        },
        {
            "name": "start",
            "after": ["unlock"],
            "check": f"test -e {started}",
            # the daemon's env var is not visible to the job, and output is redacted
            "run": f'echo "env=${{FL_LOCAL_KEY:-unset}}"; touch {started}',
        },
    )
    engine = Engine(DefaultConnector(), Settings(), SecretResolver(interactive=False))
    status = await engine.status(m)
    assert status.state is MachineState.PENDING
    assert len(status.probe.boot_id) == 36  # this host's real boot_id

    report = await engine.run(m, RunOptions())
    assert [j.status for j in report.jobs] == [JobStatus.RAN, JobStatus.RAN]
    assert report.jobs[1].run.stdout.strip() == "env=unset"
    assert report.state is MachineState.READY


@pytest.mark.parametrize("key", ["host", "user", "port", "identity", "mac"])
def test_local_rejects_ssh_settings(key):
    value = {"port": 22}.get(key, "aa:bb:cc:dd:ee:ff" if key == "mac" else "x")
    with pytest.raises(ConfigError, match=f"machines.pc.{key}: not used by a local machine"):
        parse_config({"machines": {"pc": {"local": True, key: value}}})


def test_remote_still_requires_host_and_user():
    with pytest.raises(ConfigError, match="missing required key 'host'"):
        parse_config({"machines": {"pc": {"user": "u"}}})


def test_cli_local_machine(config_path: Path):
    runner = CliRunner()
    r = runner.invoke(app, ["machine", "add", "pc", "--local"])
    assert r.exit_code == 0, r.output
    assert "local: true" in config_path.read_text()
    r = runner.invoke(app, ["machine", "add", "x"])
    assert r.exit_code == 2 and "--local" in r.stderr
    r = runner.invoke(app, ["job", "add", "pc", "hello", "--check", "false", "--run", "echo hi"])
    assert r.exit_code == 0
    r = runner.invoke(app, ["machine", "ls"])
    assert "local" in r.stdout
    r = runner.invoke(app, ["status", "pc", "--json"])
    data = json.loads(r.stdout)[0]
    assert data["reachable"] and data["state"] == "pending"
    assert r.exit_code == 4

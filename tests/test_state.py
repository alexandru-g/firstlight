from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from firstlight.cli.app import app
from firstlight.cli.context import STATE
from firstlight.config import Settings, parse_config
from firstlight.engine import Engine, RunOptions
from firstlight.secrets import SecretResolver
from firstlight.state import MIGRATIONS, TAIL_BYTES, StateDB, tail
from tests.fakes import FakeConnector, FakeHost

BOOT_A = "aaaaaaaa-0000-0000-0000-000000000000"
BOOT_B = "bbbbbbbb-0000-0000-0000-000000000000"


def _machine(*jobs):
    raw = {"machines": {"lab": {"host": "h", "user": "root", "jobs": list(jobs)}}}
    return parse_config(raw).machine("lab")


def _job(name, after=(), **extra):
    return {
        "name": name,
        "check": f"test {name}",
        "run": f"set {name}",
        "after": list(after),
        **extra,
    }


async def _status(host: FakeHost, m):
    eng = Engine(FakeConnector({"lab": host}), Settings(), SecretResolver(interactive=False))
    return await eng.status(m)


async def _run(host: FakeHost, m, env=None):
    resolver = SecretResolver(interactive=False, env=env or {})
    eng = Engine(FakeConnector({"lab": host}), Settings(), resolver)
    return await eng.run(m, RunOptions(include_manual=True)), resolver


@pytest.fixture
def db(tmp_path: Path):
    with StateDB(tmp_path / "state.db") as d:
        yield d


# --------------------------------------------------------------------------- schema


def test_migrations_and_permissions(tmp_path: Path):
    path = tmp_path / "s" / "state.db"
    with StateDB(path) as d:
        assert d.schema_version == len(MIGRATIONS)
    assert path.stat().st_mode & 0o777 == 0o600
    with StateDB(path) as d:  # reopening is a no-op
        assert d.schema_version == len(MIGRATIONS)


def test_refuses_newer_schema(tmp_path: Path):
    path = tmp_path / "state.db"
    StateDB(path).close()
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA user_version = {len(MIGRATIONS) + 1}")
    conn.close()
    with pytest.raises(RuntimeError, match="upgrade firstlight"):
        StateDB(path)


# --------------------------------------------------------------------------- boots


async def test_boot_id_change_detection(db: StateDB):
    m = _machine(_job("a"))
    host = FakeHost(boot_id=BOOT_A)

    first = db.observe(await _status(host, m), now=1000)
    assert first.first_seen and first.new_boot and first.previous_boot_id is None

    same = db.observe(await _status(host, m), now=1060)
    assert not same.first_seen and not same.new_boot

    host.reboot(BOOT_B)
    changed = db.observe(await _status(host, m), now=2000)
    assert changed.new_boot and not changed.first_seen
    assert changed.previous_boot_id == BOOT_A
    assert db.last_boot("lab") == BOOT_B
    assert [b["boot_id"] for b in db.boots("lab")] == [BOOT_B, BOOT_A]


async def test_offline_keeps_last_boot(db: StateDB):
    m = _machine(_job("a"))
    host = FakeHost(boot_id=BOOT_A)
    db.observe(await _status(host, m), now=1000)
    host.reachable = False
    assert db.observe(await _status(host, m), now=1100) is None
    st = db.machine_state("lab")
    assert st["reachable"] == 0 and st["state"] == "offline"
    assert st["boot_id"] == BOOT_A and st["last_seen_at"] == 1000
    assert "no route" in st["error"]
    # coming back on the same boot is not a new boot
    host.reachable = True
    assert not db.observe(await _status(host, m), now=1200).new_boot


async def test_ready_at_recorded_once_per_boot(db: StateDB):
    m = _machine(_job("a"))
    host = FakeHost(boot_id=BOOT_A, uptime=100)
    db.observe(await _status(host, m), now=1000)
    assert db.boots("lab")[0]["ready_at"] is None
    report, _ = await _run(host, m)
    db.observe(report, now=1050)
    db.observe(report, now=1100)
    boot = db.boots("lab")[0]
    assert boot["ready_at"] == 1050
    assert boot["booted_at"] == pytest.approx(900)


# --------------------------------------------------------------------------- runs


async def test_record_and_read_runs(db: StateDB):
    m = _machine(_job("unlock"), _job("mount", after=["unlock"], run="fail"))
    host = FakeHost(boot_id=BOOT_A)
    report, _ = await _run(host, m)
    run_id = db.record_run(report, trigger="cli", started_at=100, finished_at=103)
    runs = db.runs("lab")
    assert [r.id for r in runs] == [run_id]
    r = runs[0]
    assert (r.trigger, r.state, r.exit_code, r.boot_id) == ("cli", "partial", 1, BOOT_A)
    jobs = {j["job"]: j for j in r.jobs}
    assert jobs["unlock"]["status"] == "ran"
    assert jobs["mount"]["status"] == "failed"
    assert jobs["mount"]["run_exit"] == 1
    assert jobs["mount"]["stderr_tail"] == "boom"
    hist = db.job_history("lab", "mount")
    assert len(hist) == 1 and hist[0]["trigger"] == "cli"


async def test_job_state_tracks_last_check_and_run(db: StateDB):
    m = _machine(_job("a"))
    host = FakeHost()
    report, _ = await _run(host, m)
    db.observe(report, now=500)
    db.observe(await _status(host, m), now=600)  # a status afterwards keeps the last run
    row = db.conn.execute("SELECT * FROM job_state WHERE machine='lab' AND job='a'").fetchone()
    assert row["last_status"] == "ok"
    assert row["last_check_ok"] == 1 and row["last_check_at"] == 600
    assert row["last_run_at"] == 500 and row["last_run_exit"] == 0


async def test_secrets_never_reach_the_database(db: StateDB, tmp_path: Path):
    secret = "zfs-passphrase-9f8e7d"
    m = _machine(_job("unlock", run="echo-stdin", secret="env:K"))
    report, resolver = await _run(FakeHost(), m, env={"K": secret})
    db.record_run(report, trigger="cli", started_at=1, redact=resolver.redactor)
    db.observe(report)
    db.conn.execute("PRAGMA wal_checkpoint(FULL)")
    files = sorted(tmp_path.glob("state.db*"))  # noqa: ASYNC240 - test helper
    blob = b"".join(f.read_bytes() for f in files)
    assert secret.encode() not in blob
    assert db.runs("lab")[0].jobs[0]["stdout_tail"].startswith("got: ***")


def test_redact_hook_is_applied_on_write(db: StateDB):
    from firstlight.engine import JobOutcome, JobStatus, MachineReport
    from firstlight.ssh import ExecResult

    report = MachineReport(
        "lab",
        reachable=True,
        jobs=[
            JobOutcome(
                "j", JobStatus.FAILED, "bad TOKEN", run=ExecResult(1, "TOKEN out", "TOKEN err")
            )
        ],
    )
    db.record_run(report, trigger="cli", started_at=1, redact=lambda s: s.replace("TOKEN", "***"))
    j = db.runs("lab")[0].jobs[0]
    assert (j["reason"], j["stdout_tail"], j["stderr_tail"]) == ("bad ***", "*** out", "*** err")


def test_tail_truncates_to_last_bytes():
    assert tail(None) is None and tail("") is None
    big = "x" * 100 + "é" * TAIL_BYTES
    t = tail(big)
    assert t.startswith("…") and len(t.encode()) <= TAIL_BYTES + 4 and t.endswith("é")


# ----------------------------------------------------------- notifications & retention


def test_notification_dedupe(db: StateDB):
    assert db.last_notified("lab", BOOT_A, "manual_pending", "unlock") is None
    db.mark_notified("lab", BOOT_A, "manual_pending", "unlock", now=10)
    assert db.last_notified("lab", BOOT_A, "manual_pending", "unlock") == 10
    db.mark_notified("lab", BOOT_A, "manual_pending", "unlock", now=20)
    assert db.last_notified("lab", BOOT_A, "manual_pending", "unlock") == 20
    assert db.last_notified("lab", BOOT_B, "manual_pending", "unlock") is None


async def test_prune(db: StateDB):
    m = _machine(_job("a"))
    host = FakeHost(boot_id=BOOT_A)
    db.observe(await _status(host, m), now=0)
    report, _ = await _run(host, m)
    db.record_run(report, trigger="cli", started_at=0)
    db.record_run(report, trigger="cli", started_at=100 * 86400)
    db.mark_notified("lab", BOOT_A, "ready", now=0)
    removed = db.prune(days=30, now=100 * 86400)
    assert removed == 1
    assert len(db.runs("lab")) == 1
    assert db.conn.execute("SELECT COUNT(*) FROM job_results").fetchone()[0] == 1  # cascade
    assert db.last_notified("lab", BOOT_A, "ready") is None
    assert [b["boot_id"] for b in db.boots("lab")] == [BOOT_A]  # current boot kept


# --------------------------------------------------------------------------- CLI

CONFIG = """\
machines:
  lab:
    host: lab.ts.net
    user: root
    jobs:
      - name: unlock
        check: test unlock
        run: set unlock
      - name: mount
        after: [unlock]
        check: test mount
        run: fail
"""


@pytest.fixture
def cli_host(config_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeHost:
    config_path.write_text(CONFIG)
    host = FakeHost(boot_id=BOOT_A)
    monkeypatch.setattr(STATE, "connector_factory", lambda: FakeConnector({"lab": host}))
    return host


def fl(*args):
    return CliRunner().invoke(app, list(args))


def test_cli_run_is_recorded_and_shown_in_logs(cli_host: FakeHost):
    assert fl("run", "lab").exit_code == 1
    assert fl("run", "lab", "--dry-run").exit_code == 3  # nothing ran, so partial, not failed
    r = fl("logs", "lab", "--json")
    assert r.exit_code == 0, r.output
    data = json.loads(r.stdout)
    assert [run["dry_run"] for run in data["runs"]] == [True, False]
    assert data["state"]["boot_id"] == BOOT_A
    statuses = {j["job"]: j["status"] for j in data["runs"][1]["jobs"]}
    assert statuses == {"unlock": "ran", "mount": "failed"}

    r = fl("logs", "lab")
    assert "failed" in r.stdout and "mount" in r.stdout
    r = fl("logs", "lab", "mount")
    assert "boom" in r.stdout  # latest failure's output tail is shown
    r = fl("logs", "lab", "mount", "--json")
    assert [row["status"] for row in json.loads(r.stdout)] == ["would-run", "failed"]


def test_cli_status_reports_new_boot(cli_host: FakeHost):
    r = fl("status", "lab", "--json")
    assert json.loads(r.stdout)[0]["new_boot"] is True
    r = fl("status", "lab", "--json")
    assert json.loads(r.stdout)[0]["new_boot"] is False
    cli_host.reboot(BOOT_B)
    r = fl("status", "lab")
    assert "new boot" in r.stdout and BOOT_A[:8] in r.stdout


def test_cli_logs_unknown_machine(cli_host: FakeHost):
    r = fl("logs", "ghost")
    assert r.exit_code == 2

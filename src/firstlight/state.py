"""SQLite state and history (stdlib sqlite3).

This is a *record* of what happened: boots seen, runs, job outcomes, and which
notifications were sent. It is never used to decide whether a job is satisfied.
Live checks do that. Output tails stored here were redacted by the engine, and
are passed through the redactor again on the way in.
"""

from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from firstlight.engine import JobOutcome, MachineReport
from firstlight.paths import state_dir

TAIL_BYTES = 4096

# Each entry upgrades the schema by one version; never edit a released entry.
MIGRATIONS: list[str] = [
    # v1
    """
    CREATE TABLE machine_state (
        machine      TEXT PRIMARY KEY,
        boot_id      TEXT,
        uptime       REAL,
        reachable    INTEGER NOT NULL,
        state        TEXT NOT NULL,
        error        TEXT,
        last_seen_at REAL,
        updated_at   REAL NOT NULL
    );
    CREATE TABLE boots (
        machine       TEXT NOT NULL,
        boot_id       TEXT NOT NULL,
        booted_at     REAL,
        first_seen_at REAL NOT NULL,
        ready_at      REAL,
        PRIMARY KEY (machine, boot_id)
    );
    CREATE TABLE runs (
        id          INTEGER PRIMARY KEY,
        machine     TEXT NOT NULL,
        boot_id     TEXT,
        trigger     TEXT NOT NULL,
        dry_run     INTEGER NOT NULL DEFAULT 0,
        started_at  REAL NOT NULL,
        finished_at REAL NOT NULL,
        state       TEXT NOT NULL,
        exit_code   INTEGER NOT NULL,
        error       TEXT
    );
    CREATE INDEX runs_by_machine ON runs (machine, started_at);
    CREATE TABLE job_results (
        id            INTEGER PRIMARY KEY,
        run_id        INTEGER NOT NULL REFERENCES runs (id) ON DELETE CASCADE,
        machine       TEXT NOT NULL,
        job           TEXT NOT NULL,
        status        TEXT NOT NULL,
        reason        TEXT,
        check_exit    INTEGER,
        run_exit      INTEGER,
        recheck_exit  INTEGER,
        run_timed_out INTEGER NOT NULL DEFAULT 0,
        run_duration  REAL,
        stdout_tail   TEXT,
        stderr_tail   TEXT
    );
    CREATE INDEX job_results_by_run ON job_results (run_id);
    CREATE INDEX job_results_by_job ON job_results (machine, job);
    CREATE TABLE job_state (
        machine        TEXT NOT NULL,
        job            TEXT NOT NULL,
        last_status    TEXT,
        last_check_at  REAL,
        last_check_ok  INTEGER,
        last_run_at    REAL,
        last_run_exit  INTEGER,
        PRIMARY KEY (machine, job)
    );
    CREATE TABLE notifications (
        machine TEXT NOT NULL,
        boot_id TEXT NOT NULL,
        kind    TEXT NOT NULL,
        job     TEXT NOT NULL DEFAULT '',
        sent_at REAL NOT NULL,
        PRIMARY KEY (machine, boot_id, kind, job)
    );
    """,
]

Redact = Callable[[str], str]


def _identity(s: str) -> str:
    return s


def tail(text: str | None, limit: int = TAIL_BYTES) -> str | None:
    if not text:
        return None
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return "…" + raw[-limit:].decode("utf-8", "ignore")


@dataclass(frozen=True)
class BootObservation:
    boot_id: str
    previous_boot_id: str | None
    first_seen: bool  # no earlier record for this machine at all

    @property
    def new_boot(self) -> bool:
        return self.previous_boot_id != self.boot_id


@dataclass(frozen=True)
class RunRecord:
    id: int
    machine: str
    boot_id: str | None
    trigger: str
    dry_run: bool
    started_at: float
    finished_at: float
    state: str
    exit_code: int
    error: str | None
    jobs: list[dict[str, Any]]


class StateDB:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or state_dir() / "state.db"
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        new = not self.path.exists()
        self.conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        if new:
            os.chmod(self.path, 0o600)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=10000")
        self.migrate()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> StateDB:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    @property
    def schema_version(self) -> int:
        return self.conn.execute("PRAGMA user_version").fetchone()[0]

    def migrate(self) -> None:
        with self.tx() as c:
            version = c.execute("PRAGMA user_version").fetchone()[0]
            if version > len(MIGRATIONS):
                raise RuntimeError(
                    f"{self.path} has schema v{version}, newer than this firstlight "
                    f"(v{len(MIGRATIONS)}); upgrade firstlight"
                )
            for i, script in enumerate(MIGRATIONS[version:], start=version + 1):
                for statement in script.split(";"):
                    if statement.strip():
                        c.execute(statement)
                c.execute(f"PRAGMA user_version = {i}")

    # ----------------------------------------------------------------- observations

    def observe(self, report: MachineReport, now: float | None = None) -> BootObservation | None:
        """Record what a status/run saw. Returns boot info when the machine was reachable."""
        now = time.time() if now is None else now
        probe = report.probe
        with self.tx() as c:
            prev = c.execute(
                "SELECT boot_id FROM machine_state WHERE machine = ?", (report.machine,)
            ).fetchone()
            if probe is None:
                c.execute(
                    """INSERT INTO machine_state (machine, reachable, state, error, updated_at)
                       VALUES (?, 0, ?, ?, ?)
                       ON CONFLICT (machine) DO UPDATE SET
                         reachable = 0, state = excluded.state, error = excluded.error,
                         updated_at = excluded.updated_at""",
                    (report.machine, report.state.value, report.error, now),
                )
                return None
            c.execute(
                """INSERT INTO machine_state
                     (machine, boot_id, uptime, reachable, state, error, last_seen_at, updated_at)
                   VALUES (?, ?, ?, 1, ?, ?, ?, ?)
                   ON CONFLICT (machine) DO UPDATE SET
                     boot_id = excluded.boot_id, uptime = excluded.uptime, reachable = 1,
                     state = excluded.state, error = excluded.error,
                     last_seen_at = excluded.last_seen_at, updated_at = excluded.updated_at""",
                (
                    report.machine,
                    probe.boot_id,
                    probe.uptime,
                    report.state.value,
                    report.error,
                    now,
                    now,
                ),
            )
            c.execute(
                """INSERT OR IGNORE INTO boots (machine, boot_id, booted_at, first_seen_at)
                   VALUES (?, ?, ?, ?)""",
                (report.machine, probe.boot_id, now - probe.uptime, now),
            )
            if report.state.value == "ready":
                c.execute(
                    """UPDATE boots SET ready_at = ?
                       WHERE machine = ? AND boot_id = ? AND ready_at IS NULL""",
                    (now, report.machine, probe.boot_id),
                )
            for j in report.jobs:
                self._job_state(c, report.machine, j, now)
        return BootObservation(
            boot_id=probe.boot_id,
            previous_boot_id=prev["boot_id"] if prev else None,
            first_seen=prev is None or prev["boot_id"] is None,
        )

    @staticmethod
    def _job_state(c: sqlite3.Connection, machine: str, j: JobOutcome, now: float) -> None:
        checked = j.recheck or j.check
        c.execute(
            """INSERT INTO job_state
                 (machine, job, last_status, last_check_at, last_check_ok,
                  last_run_at, last_run_exit)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (machine, job) DO UPDATE SET
                 last_status = excluded.last_status,
                 last_check_at = COALESCE(excluded.last_check_at, job_state.last_check_at),
                 last_check_ok = COALESCE(excluded.last_check_ok, job_state.last_check_ok),
                 last_run_at = COALESCE(excluded.last_run_at, job_state.last_run_at),
                 last_run_exit = CASE WHEN excluded.last_run_at IS NULL
                                 THEN job_state.last_run_exit ELSE excluded.last_run_exit END""",
            (
                machine,
                j.job,
                j.status.value,
                now if checked else None,
                None if checked is None else int(checked.ok),
                now if j.run else None,
                j.run.exit_code if j.run else None,
            ),
        )

    def last_boot(self, machine: str) -> str | None:
        row = self.conn.execute(
            "SELECT boot_id FROM machine_state WHERE machine = ?", (machine,)
        ).fetchone()
        return row["boot_id"] if row else None

    def machine_state(self, machine: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM machine_state WHERE machine = ?", (machine,)
        ).fetchone()
        return dict(row) if row else None

    def boots(self, machine: str, limit: int = 10) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """SELECT * FROM boots WHERE machine = ?
               ORDER BY first_seen_at DESC LIMIT ?""",
            (machine, limit),
        )
        return [dict(r) for r in rows]

    # ----------------------------------------------------------------- runs

    def record_run(
        self,
        report: MachineReport,
        *,
        trigger: str,
        started_at: float,
        finished_at: float | None = None,
        dry_run: bool = False,
        redact: Redact = _identity,
    ) -> int:
        finished_at = time.time() if finished_at is None else finished_at
        with self.tx() as c:
            cur = c.execute(
                """INSERT INTO runs (machine, boot_id, trigger, dry_run, started_at,
                                     finished_at, state, exit_code, error)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    report.machine,
                    report.probe.boot_id if report.probe else None,
                    trigger,
                    int(dry_run),
                    started_at,
                    finished_at,
                    report.state.value,
                    int(report.exit_code),
                    redact(report.error) if report.error else None,
                ),
            )
            run_id = int(cur.lastrowid or 0)
            for j in report.jobs:
                out = j.run
                c.execute(
                    """INSERT INTO job_results
                         (run_id, machine, job, status, reason, check_exit, run_exit,
                          recheck_exit, run_timed_out, run_duration, stdout_tail, stderr_tail)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        run_id,
                        report.machine,
                        j.job,
                        j.status.value,
                        redact(j.reason) if j.reason else None,
                        j.check.exit_code if j.check else None,
                        out.exit_code if out else None,
                        j.recheck.exit_code if j.recheck else None,
                        int(bool(out and out.timed_out)),
                        out.duration if out else None,
                        tail(redact(out.stdout)) if out else None,
                        tail(redact(out.stderr)) if out else None,
                    ),
                )
        return run_id

    def runs(self, machine: str, limit: int = 20) -> list[RunRecord]:
        rows = self.conn.execute(
            "SELECT * FROM runs WHERE machine = ? ORDER BY started_at DESC, id DESC LIMIT ?",
            (machine, limit),
        ).fetchall()
        out = []
        for r in rows:
            jobs = [
                dict(j)
                for j in self.conn.execute(
                    "SELECT * FROM job_results WHERE run_id = ? ORDER BY id", (r["id"],)
                )
            ]
            out.append(
                RunRecord(
                    id=r["id"],
                    machine=r["machine"],
                    boot_id=r["boot_id"],
                    trigger=r["trigger"],
                    dry_run=bool(r["dry_run"]),
                    started_at=r["started_at"],
                    finished_at=r["finished_at"],
                    state=r["state"],
                    exit_code=r["exit_code"],
                    error=r["error"],
                    jobs=jobs,
                )
            )
        return out

    def job_history(self, machine: str, job: str, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """SELECT jr.*, r.started_at, r.trigger, r.boot_id, r.dry_run
               FROM job_results jr JOIN runs r ON r.id = jr.run_id
               WHERE jr.machine = ? AND jr.job = ?
               ORDER BY r.started_at DESC, jr.id DESC LIMIT ?""",
            (machine, job, limit),
        )
        return [dict(r) for r in rows]

    # ----------------------------------------------------------------- notifications

    def last_notified(self, machine: str, boot_id: str, kind: str, job: str = "") -> float | None:
        row = self.conn.execute(
            """SELECT sent_at FROM notifications
               WHERE machine = ? AND boot_id = ? AND kind = ? AND job = ?""",
            (machine, boot_id, kind, job),
        ).fetchone()
        return row["sent_at"] if row else None

    def mark_notified(
        self, machine: str, boot_id: str, kind: str, job: str = "", now: float | None = None
    ) -> None:
        with self.tx() as c:
            c.execute(
                """INSERT INTO notifications (machine, boot_id, kind, job, sent_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT (machine, boot_id, kind, job)
                   DO UPDATE SET sent_at = excluded.sent_at""",
                (machine, boot_id, kind, job, time.time() if now is None else now),
            )

    # ----------------------------------------------------------------- retention

    def prune(self, days: int, now: float | None = None) -> int:
        """Delete history older than `days`, keeping each machine's latest boot.

        Returns the number of runs removed.
        """
        cutoff = (time.time() if now is None else now) - days * 86400
        with self.tx() as c:
            removed = c.execute("DELETE FROM runs WHERE started_at < ?", (cutoff,)).rowcount
            c.execute("DELETE FROM notifications WHERE sent_at < ?", (cutoff,))
            c.execute(
                """DELETE FROM boots WHERE first_seen_at < ?
                   AND boot_id NOT IN (SELECT boot_id FROM machine_state
                                       WHERE machine_state.machine = boots.machine
                                         AND boot_id IS NOT NULL)""",
                (cutoff,),
            )
        return removed

    def forget_machine(self, machine: str) -> None:
        with self.tx() as c:
            for table in ("runs", "boots", "job_state", "notifications", "machine_state"):
                c.execute(f"DELETE FROM {table} WHERE machine = ?", (machine,))  # noqa: S608

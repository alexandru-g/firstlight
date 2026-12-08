"""`fl watch`: the polling daemon.

Every `poll_interval` seconds, for each enabled machine:

1. connect, read boot_id, evaluate checks in DAG order, and run the failing
   `mode: auto` jobs whose dependencies are satisfied (manual jobs are never
   run here; they become `pending`);
2. record the observation (and the run, if anything ran) in SQLite;
3. emit notifications: new boot, job failed, manual job pending, ready.
   Each is sent once per boot (manual reminders every `remind_after`);
4. rewrite `status.json` in the state directory with every machine's latest
   result (see `snapshot_document`), so other tools (a Stream Deck key, a status
   bar) can read the daemon's view without re-running checks. The file is
   removed when the daemon stops, so its presence means "the daemon is running".

Failing auto jobs are retried with exponential backoff per boot, so a broken
job doesn't hammer the machine every poll. A reboot resets the backoff.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from firstlight import jsonfile
from firstlight.config import Config, Machine
from firstlight.engine import Engine, JobStatus, MachineReport, MachineState, Probe, RunOptions
from firstlight.errors import ConfigError
from firstlight.lock import LockedError, machine_lock
from firstlight.notify import (
    JOB_FAILED,
    MANUAL_PENDING,
    NEW_BOOT,
    READY,
    Event,
    NotifierHub,
    build_hub,
)
from firstlight.paths import state_dir
from firstlight.render import fmt_uptime, report_dict
from firstlight.secrets import SecretResolver
from firstlight.ssh import Connector
from firstlight.state import BootObservation, StateDB

log = logging.getLogger("firstlight.watch")

FRESH_BOOT_SECONDS = 600  # a boot first seen with less uptime than this counts as "just booted"
CONFIG_CHECK_SECONDS = 5
PRUNE_EVERY_SECONDS = 3600
SNAPSHOT_VERSION = 1
STATUS_FILE = "status.json"


@dataclass
class Backoff:
    boot_id: str
    failures: int
    next_attempt: float


class Watcher:
    def __init__(
        self,
        config_path: Path,
        load: Callable[[], Config],
        connector: Connector,
        db: StateDB,
        *,
        http: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.time,
        status_path: Path | None = None,
        publish: bool = True,
    ) -> None:
        self.config_path = config_path
        self._load = load
        self.connector = connector
        self.db = db
        self.clock = clock
        self.http = http or httpx.AsyncClient(timeout=10)
        # One resolver for the daemon's lifetime: every secret it ever resolves is redacted.
        self.resolver = SecretResolver(interactive=False)
        self.backoff: dict[tuple[str, str], Backoff] = {}
        self.online: dict[str, bool] = {}
        self._mtime: float | None = None
        self.config = self._load()
        self._mtime = self._config_mtime()
        self.hub: NotifierHub = build_hub(self.config, self.http, self.resolver)
        self._last_prune = 0.0
        self.status_path = status_path or state_dir() / STATUS_FILE
        self.publish = publish  # write status.json (off for `fl watch --once`)
        self.snapshots: dict[str, dict[str, Any]] = {}

    # ----------------------------------------------------------------- config

    def _config_mtime(self) -> float | None:
        try:
            return self.config_path.stat().st_mtime
        except OSError:
            return None

    async def maybe_reload(self) -> bool:
        mtime = self._config_mtime()
        if mtime == self._mtime:
            return False
        self._mtime = mtime
        try:
            config = self._load()
        except ConfigError as e:
            log.error("config changed but is invalid; keeping the previous one:\n%s", e)
            return False
        await self.hub.aclose()
        self.config = config
        self.hub = build_hub(config, self.http, self.resolver)
        log.info("config reloaded: %d machine(s)", len(config.machines))
        return True

    # ----------------------------------------------------------------- one poll

    def _excluded(self, machine: str) -> Callable[[Probe], set[str]]:
        def exclude(probe: Probe) -> set[str]:
            now = self.clock()
            out = set()
            for (m, job), b in list(self.backoff.items()):
                if m != machine:
                    continue
                if b.boot_id != probe.boot_id:
                    del self.backoff[(m, job)]  # new boot: start over
                elif b.next_attempt > now:
                    out.add(job)
            return out

        return exclude

    async def cycle(self, machine: Machine) -> MachineReport | None:
        """Poll one machine once. Returns the report, or None if it was busy."""
        settings = self.config.settings
        engine = Engine(self.connector, settings, self.resolver)
        opts = RunOptions(include_manual=False, exclude=self._excluded(machine.name))
        started = self.clock()
        try:
            with machine_lock(machine.name, wait=0):
                report = await engine.run(machine, opts)
        except LockedError:
            log.info("%s: busy (fl run in progress), skipping this poll", machine.name)
            return None

        now = self.clock()
        boot = self.db.observe(report, now=now)
        if any(j.status in (JobStatus.RAN, JobStatus.FAILED) for j in report.jobs):
            self.db.record_run(
                report, trigger="watch", started_at=started, finished_at=now,
                redact=self.resolver.redactor,
            )  # fmt: skip

        self._log_transition(machine, report)
        if report.probe is not None and boot is not None:
            self._update_backoff(machine, report, now)
        self._publish_snapshot(machine, report, boot, now)
        if report.probe is None or boot is None:
            return report
        await self._notify(machine, report, boot, now)
        await self.hub.publish_state(report)
        return report

    # ----------------------------------------------------------------- status.json

    def machine_snapshot(
        self, machine: Machine, report: MachineReport, boot: BootObservation | None, now: float
    ) -> dict[str, Any]:
        """`fl status --json`'s shape for one machine, plus the daemon's own knowledge.

        Command output (check/run/recheck) is left out: it can be large, and the
        file is meant to be polled. Use `fl logs` for it.
        """
        data = report_dict(report, boot)
        boot_id = report.probe.boot_id if report.probe else None
        waiting: list[str] = []
        failing: list[str] = []
        for job in data["jobs"]:
            for key in ("check", "run", "recheck"):
                job.pop(key, None)
            b = self.backoff.get((machine.name, job["name"]))
            backing_off = b is not None and boot_id is not None and b.boot_id == boot_id
            job["waiting"] = job["status"] == JobStatus.PENDING.value
            job["failing"] = job["status"] == JobStatus.FAILED.value or backing_off
            job["failures"] = b.failures if backing_off and b else 0
            job["retry_at"] = round(b.next_attempt, 3) if backing_off and b else None
            if job["waiting"]:
                waiting.append(job["name"])
            if job["failing"]:
                failing.append(job["name"])
        data["polled_at"] = round(now, 3)
        data["poll_interval"] = machine.poll_interval or self.config.settings.poll_interval
        data["waiting"] = waiting
        data["failing"] = failing
        return data

    def snapshot_document(self) -> dict[str, Any]:
        """The whole status.json: enabled machines in config order, last poll of each."""
        machines = [
            self.snapshots[m.name]
            for m in self.config.machines.values()
            if m.enabled and m.name in self.snapshots
        ]
        return {
            "version": SNAPSHOT_VERSION,
            "updated_at": round(self.clock(), 3),
            "pid": os.getpid(),
            "machines": machines,
        }

    def _publish_snapshot(
        self, machine: Machine, report: MachineReport, boot: BootObservation | None, now: float
    ) -> None:
        self.snapshots[machine.name] = self.machine_snapshot(machine, report, boot, now)
        if not self.publish:
            return
        try:
            jsonfile.write_atomic(self.status_path, self.snapshot_document())
        except OSError as e:
            log.warning("cannot write %s: %s", self.status_path, e)

    def remove_snapshot(self) -> None:
        if not self.publish:
            return
        with contextlib.suppress(OSError):
            self.status_path.unlink(missing_ok=True)

    def _log_transition(self, machine: Machine, report: MachineReport) -> None:
        was = self.online.get(machine.name)
        now_online = report.probe is not None
        self.online[machine.name] = now_online
        if now_online and was is not True:
            log.info(
                "%s: online, boot %s, %s",
                machine.name,
                report.probe.boot_id[:8] if report.probe else "?",
                report.state.value,
            )
        elif not now_online and was is not False:
            log.info("%s: offline (%s)", machine.name, report.error)
        for j in report.jobs:
            if j.status is JobStatus.RAN:
                log.info("%s: ran %s", machine.name, j.job)
            elif j.status is JobStatus.FAILED:
                log.warning("%s: %s failed: %s", machine.name, j.job, j.reason)

    def _update_backoff(self, machine: Machine, report: MachineReport, now: float) -> None:
        assert report.probe is not None  # noqa: S101
        boot_id = report.probe.boot_id
        settings = self.config.settings
        interval = machine.poll_interval or settings.poll_interval
        for j in report.jobs:
            key = (machine.name, j.job)
            if j.status is JobStatus.FAILED:
                prev = self.backoff.get(key)
                failures = prev.failures + 1 if prev and prev.boot_id == boot_id else 1
                delay = min(interval * 2**failures, settings.max_backoff)
                self.backoff[key] = Backoff(boot_id, failures, now + delay)
                log.info("%s: will retry %s in %s", machine.name, j.job, fmt_uptime(delay))
            elif j.status.satisfied:
                self.backoff.pop(key, None)

    async def _once(
        self, machine: str, boot_id: str, kind: str, event: Event, job: str = "",
        remind_after: float | None = None,
    ) -> None:  # fmt: skip
        """Emit an event once per (boot, kind, job); re-emit after `remind_after` if set."""
        last = self.db.last_notified(machine, boot_id, kind, job)
        if last is not None and (remind_after is None or self.clock() - last < remind_after):
            return
        if await self.hub.emit(event):
            self.db.mark_notified(machine, boot_id, kind, job, now=self.clock())

    def _previous_boot(self, machine: str) -> str | None:
        boots = self.db.boots(machine, 2)
        return boots[1]["boot_id"] if len(boots) > 1 else None

    async def _notify(
        self, machine: Machine, report: MachineReport, boot: BootObservation, now: float
    ) -> None:
        assert report.probe is not None  # noqa: S101
        name, boot_id, uptime = machine.name, report.probe.boot_id, report.probe.uptime
        quiet = boot.first_seen and uptime >= max(
            FRESH_BOOT_SECONDS, 3 * (machine.poll_interval or self.config.settings.poll_interval)
        )
        if boot.new_boot and quiet:
            # First time we see this machine and it booted long ago: nothing to announce.
            self.db.mark_notified(name, boot_id, NEW_BOOT, now=now)
            if report.state is MachineState.READY:
                self.db.mark_notified(name, boot_id, READY, now=now)
        else:
            # Sent once per boot; retried on later polls if delivery failed.
            previous = boot.previous_boot_id if boot.new_boot else self._previous_boot(name)
            prev = f", previous {previous[:8]}" if previous else ""
            await self._once(
                name, boot_id, NEW_BOOT,
                Event(
                    NEW_BOOT, name, f"{name} booted",
                    f"New boot {boot_id[:8]} detected (up {fmt_uptime(uptime)}{prev}). "
                    f"Evaluating {len(machine.jobs)} job(s).",
                    boot_id=boot_id,
                ),
            )  # fmt: skip

        for j in report.jobs:
            if j.status is JobStatus.FAILED:
                detail = (j.run.stderr or j.run.stdout).strip().splitlines()[-3:] if j.run else []
                message = j.reason + ("\n" + "\n".join(detail) if detail else "")
                await self._once(
                    name, boot_id, JOB_FAILED,
                    Event(JOB_FAILED, name, f"{name}: {j.job} failed", message,
                          boot_id=boot_id, job=j.job),
                    job=j.job,
                )  # fmt: skip
            elif j.status is JobStatus.PENDING:
                job = machine.job(j.job)
                desc = f" ({job.description})" if job.description else ""
                await self._once(
                    name, boot_id, MANUAL_PENDING,
                    Event(
                        MANUAL_PENDING, name, f"{name}: {j.job} needs you",
                        f"Manual job {j.job}{desc} is waiting. Run: fl run {name}",
                        boot_id=boot_id, job=j.job,
                    ),
                    job=j.job,
                    remind_after=self.config.settings.remind_after,
                )  # fmt: skip

        if report.state is MachineState.READY:
            await self._once(
                name, boot_id, READY,
                Event(
                    READY, name, f"{name} is ready",
                    f"All {len(report.jobs)} job(s) satisfied, {fmt_uptime(uptime)} after boot.",
                    boot_id=boot_id,
                ),
            )  # fmt: skip

    # ----------------------------------------------------------------- loop

    async def run_once(self) -> list[MachineReport]:
        machines = [m for m in self.config.machines.values() if m.enabled]
        results = await asyncio.gather(*(self.cycle(m) for m in machines))
        return [r for r in results if r is not None]

    async def _machine_loop(self, name: str, stop: asyncio.Event) -> None:
        while not stop.is_set():
            machine = self.config.machines.get(name)
            if machine is None or not machine.enabled:
                return
            try:
                await self.cycle(machine)
            except Exception as e:  # keep polling; one bad cycle must not kill the daemon
                log.error("%s: poll failed: %s", name, self.resolver.redactor(repr(e)))
            interval = machine.poll_interval or self.config.settings.poll_interval
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), interval)

    async def serve(self, stop: asyncio.Event) -> None:
        tasks: dict[str, asyncio.Task[None]] = {}
        log.info(
            "watching %d machine(s), config %s",
            sum(m.enabled for m in self.config.machines.values()),
            self.config_path,
        )
        try:
            while not stop.is_set():
                await self.maybe_reload()
                wanted = {n for n, m in self.config.machines.items() if m.enabled}
                for name in wanted - tasks.keys():
                    tasks[name] = asyncio.create_task(self._machine_loop(name, stop), name=name)
                for name in list(tasks):
                    if name not in wanted or tasks[name].done():
                        tasks.pop(name).cancel()
                if self.clock() - self._last_prune > PRUNE_EVERY_SECONDS:
                    self._last_prune = self.clock()
                    removed = self.db.prune(self.config.settings.history_days)
                    if removed:
                        log.info("pruned %d old run(s)", removed)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), CONFIG_CHECK_SECONDS)
        finally:
            for t in tasks.values():
                t.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)
            self.remove_snapshot()
            await self.aclose()

    async def aclose(self) -> None:
        await self.hub.aclose()
        await self.http.aclose()


def setup_logging(level: str) -> None:
    # Under systemd, journald adds timestamps; on a terminal, add our own.
    fmt = "%(levelname)s %(message)s"
    if os.isatty(2):
        fmt = "%(asctime)s " + fmt
    logging.basicConfig(level=level.upper(), format=fmt, datefmt="%H:%M:%S")
    logging.getLogger("asyncssh").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)

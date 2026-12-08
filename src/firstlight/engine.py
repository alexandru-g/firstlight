"""Evaluate and bootstrap a machine.

Checks are the source of truth: a job is satisfied only if its check exits 0
*now*. Stored state is never used to decide anything here.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Protocol

from firstlight.config import Job, Machine, Settings
from firstlight.dag import topo_order
from firstlight.errors import ExitCode
from firstlight.secrets import SecretError, SecretResolver
from firstlight.ssh import Connector, ExecResult, Executor, SSHError

PROBE_COMMAND = "cat /proc/sys/kernel/random/boot_id && cat /proc/uptime"


class JobStatus(StrEnum):
    OK = "ok"  # check passed, nothing to do
    UNSATISFIED = "unsatisfied"  # check failed (status only)
    RAN = "ran"  # ran, and the re-check passed
    FAILED = "failed"  # run or re-check failed
    SKIPPED = "skipped"  # not attempted: blocked by a dependency or not selected
    PENDING = "pending"  # manual job waiting for a human
    WOULD_RUN = "would-run"  # dry run

    @property
    def satisfied(self) -> bool:
        return self in (JobStatus.OK, JobStatus.RAN)


class MachineState(StrEnum):
    OFFLINE = "offline"
    PENDING = "pending"
    PARTIAL = "partial"
    READY = "ready"


@dataclass
class JobOutcome:
    job: str
    status: JobStatus
    reason: str = ""
    manual: bool = False
    check: ExecResult | None = None
    run: ExecResult | None = None
    recheck: ExecResult | None = None


@dataclass
class Probe:
    boot_id: str
    uptime: float


@dataclass
class MachineReport:
    machine: str
    reachable: bool
    error: str | None = None
    probe: Probe | None = None
    jobs: list[JobOutcome] = field(default_factory=list)
    connection_lost: bool = False

    @property
    def state(self) -> MachineState:
        if not self.reachable or self.connection_lost:
            return MachineState.OFFLINE
        done = sum(1 for j in self.jobs if j.status.satisfied)
        if done == len(self.jobs):
            return MachineState.READY
        return MachineState.PARTIAL if done else MachineState.PENDING

    @property
    def failed(self) -> bool:
        return any(j.status is JobStatus.FAILED for j in self.jobs)

    @property
    def exit_code(self) -> ExitCode:
        state = self.state
        if state is MachineState.OFFLINE:
            return ExitCode.OFFLINE
        if self.failed:
            return ExitCode.FAILED
        return {
            MachineState.READY: ExitCode.READY,
            MachineState.PARTIAL: ExitCode.PARTIAL,
            MachineState.PENDING: ExitCode.PENDING,
        }[state]


_SEVERITY = [ExitCode.READY, ExitCode.PARTIAL, ExitCode.PENDING, ExitCode.FAILED, ExitCode.OFFLINE]


def worst_exit_code(codes: Iterable[int]) -> int:
    """Combine per-machine codes: offline > failed > pending > partial > ready."""
    return max(codes, key=_SEVERITY.index, default=ExitCode.READY)


class Observer(Protocol):
    def job_started(self, job: Job, phase: str) -> None: ...

    def job_finished(self, outcome: JobOutcome) -> None: ...


class _NullObserver:
    def job_started(self, job: Job, phase: str) -> None:
        pass

    def job_finished(self, outcome: JobOutcome) -> None:
        pass


ConfirmFn = Callable[[Job], Awaitable[bool]]


@dataclass
class RunOptions:
    dry_run: bool = False
    only: frozenset[str] | None = None  # None = every job
    force: frozenset[str] = frozenset()
    include_manual: bool = False  # --yes
    confirm: ConfirmFn | None = None  # ask about manual jobs (interactive runs)
    # Jobs not to run in this pass, decided once the boot is known (daemon backoff).
    exclude: Callable[[Probe], Iterable[str]] | None = None


# --------------------------------------------------------------------------- probing


def parse_probe(stdout: str) -> Probe:
    lines = [line.strip() for line in stdout.strip().splitlines() if line.strip()]
    if len(lines) < 2:
        raise ValueError(f"unexpected probe output: {stdout!r}")
    return Probe(boot_id=lines[0], uptime=float(lines[1].split()[0]))


async def probe(ex: Executor, settings: Settings) -> Probe:
    res = await ex.exec(PROBE_COMMAND, timeout=settings.check_timeout)
    if not res.ok:
        raise SSHError(f"cannot read boot_id: {res.describe()}: {res.stderr.strip()[:200]}")
    try:
        return parse_probe(res.stdout)
    except ValueError as e:
        raise SSHError(str(e)) from None


# --------------------------------------------------------------------------- engine


class Engine:
    def __init__(
        self,
        connector: Connector,
        settings: Settings,
        resolver: SecretResolver,
        observer: Observer | None = None,
    ) -> None:
        self.connector = connector
        self.settings = settings
        self.resolver = resolver
        self.observer = observer or _NullObserver()

    def _redact(self, res: ExecResult | None) -> ExecResult | None:
        if res is None or not self.resolver.redactor:
            return res
        r = self.resolver.redactor
        return replace(res, stdout=r(res.stdout), stderr=r(res.stderr))

    async def _connect(self, machine: Machine) -> tuple[Executor | None, MachineReport]:
        report = MachineReport(machine=machine.name, reachable=False)
        try:
            ex = await self.connector.connect(machine, self.settings)
        except SSHError as e:
            report.error = str(e)
            return None, report
        try:
            report.probe = await probe(ex, self.settings)
        except SSHError as e:
            await ex.close()
            report.error = f"{machine.name}: {e}"
            return None, report
        report.reachable = True
        return ex, report

    async def _check(self, ex: Executor, job: Job, phase: str = "check") -> ExecResult:
        self.observer.job_started(job, phase)
        res = await ex.exec(job.check, timeout=self.settings.check_timeout)
        return self._redact(res)  # type: ignore[return-value]

    def _finish(self, report: MachineReport, outcome: JobOutcome) -> JobOutcome:
        report.jobs.append(outcome)
        self.observer.job_finished(outcome)
        return outcome

    def _lost(self, report: MachineReport, machine: Machine, order: list[str], err: SSHError):
        """Connection dropped mid-way: report what we know, mark the rest as not attempted."""
        report.connection_lost = True
        report.error = self.resolver.redactor(str(err))
        seen = {j.job for j in report.jobs}
        for name in order:
            if name not in seen:
                job = machine.job(name)
                self._finish(
                    report,
                    JobOutcome(name, JobStatus.SKIPPED, "connection lost", manual=job.manual),
                )

    async def status(self, machine: Machine) -> MachineReport:
        """Evaluate checks in DAG order; dependents of unsatisfied jobs are skipped."""
        ex, report = await self._connect(machine)
        if ex is None:
            return report
        order = topo_order(machine.deps)
        satisfied: dict[str, bool] = {}
        try:
            for name in order:
                job = machine.job(name)
                blocked = [d for d in job.after if not satisfied.get(d)]
                if blocked:
                    satisfied[name] = False
                    self._finish(
                        report,
                        JobOutcome(
                            name, JobStatus.SKIPPED, f"blocked by {', '.join(blocked)}", job.manual
                        ),
                    )
                    continue
                res = await self._check(ex, job)
                satisfied[name] = res.ok
                status = JobStatus.OK if res.ok else JobStatus.UNSATISFIED
                reason = "" if res.ok else f"check: {res.describe()}"
                self._finish(report, JobOutcome(name, status, reason, job.manual, check=res))
        except SSHError as e:
            self._lost(report, machine, order, e)
        finally:
            await ex.close()
        return report

    async def run(self, machine: Machine, opts: RunOptions) -> MachineReport:
        """Run only what is not satisfied, in DAG order, re-checking after each run."""
        ex, report = await self._connect(machine)
        if ex is None:
            return report
        order = topo_order(machine.deps)
        only = opts.only
        if opts.force:
            only = (only or frozenset()) | opts.force
        assert report.probe is not None  # noqa: S101 - set by _connect
        excluded = frozenset(opts.exclude(report.probe)) if opts.exclude else frozenset()
        satisfied: dict[str, bool] = {}
        try:
            for name in order:
                job = machine.job(name)
                outcome = await self._run_one(ex, job, opts, only, excluded, satisfied)
                satisfied[name] = outcome.status.satisfied or outcome.status is JobStatus.WOULD_RUN
                self._finish(report, outcome)
        except SSHError as e:
            self._lost(report, machine, order, e)
        finally:
            await ex.close()
        return report

    async def _run_one(
        self,
        ex: Executor,
        job: Job,
        opts: RunOptions,
        only: frozenset[str] | None,
        excluded: frozenset[str],
        satisfied: dict[str, bool],
    ) -> JobOutcome:
        out = JobOutcome(job.name, JobStatus.SKIPPED, manual=job.manual)
        blocked = [d for d in job.after if not satisfied.get(d)]
        if blocked:
            out.reason = f"blocked by {', '.join(blocked)}"
            return out
        forced = job.name in opts.force
        out.check = await self._check(ex, job)
        if out.check.ok and not forced:
            out.status = JobStatus.OK
            return out
        if only is not None and job.name not in only:
            out.reason = "not selected"
            return out
        if job.name in excluded:
            out.reason = "backing off after a failure"
            return out
        why = "forced" if out.check.ok else f"check: {out.check.describe()}"
        if opts.dry_run:
            out.status = JobStatus.WOULD_RUN
            out.reason = why
            return out
        if job.manual and not opts.include_manual:
            approved = opts.confirm is not None and await opts.confirm(job)
            if not approved:
                out.status = JobStatus.PENDING
                out.reason = (
                    "declined"
                    if opts.confirm is not None
                    else "manual job: use --yes or a terminal"
                )
                return out

        stdin = None
        if job.secret is not None:
            try:
                secret = await self.resolver.resolve(job.secret, f"{job.name} secret")
            except SecretError as e:
                out.status = JobStatus.FAILED
                out.reason = self.resolver.redactor(str(e))
                return out
            stdin = secret.reveal() + "\n"

        self.observer.job_started(job, "run")
        timeout = job.timeout or self.settings.job_timeout
        out.run = self._redact(await ex.exec(job.run, stdin=stdin, timeout=timeout))
        out.recheck = await self._check(ex, job, "recheck")
        if out.recheck.ok:
            out.status = JobStatus.RAN
            if not out.run.ok:
                out.reason = f"run: {out.run.describe()}, but the check passes"
        else:
            out.status = JobStatus.FAILED
            out.reason = (
                f"run: {out.run.describe()}"
                if not out.run.ok
                else f"ran, but the check still fails ({out.recheck.describe()})"
            )
        return out

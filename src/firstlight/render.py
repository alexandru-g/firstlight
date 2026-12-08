"""Human (rich) and machine (JSON) rendering of machine reports."""

from __future__ import annotations

from typing import Any

from rich.markup import escape
from rich.table import Table

from firstlight.config import Job
from firstlight.engine import JobOutcome, JobStatus, MachineReport, MachineState
from firstlight.output import console
from firstlight.ssh import ExecResult
from firstlight.state import BootObservation

TAIL_CHARS = 2000

_STATE_STYLE = {
    MachineState.READY: "bold green",
    MachineState.PARTIAL: "bold yellow",
    MachineState.PENDING: "bold yellow",
    MachineState.OFFLINE: "bold red",
}

_JOB_MARK = {
    JobStatus.OK: "[green]✓[/]",
    JobStatus.RAN: "[green]✓[/]",
    JobStatus.UNSATISFIED: "[red]✗[/]",
    JobStatus.FAILED: "[red]✗[/]",
    JobStatus.SKIPPED: "[dim]–[/]",
    JobStatus.PENDING: "[yellow]⏸[/]",
    JobStatus.WOULD_RUN: "[cyan]→[/]",
}


def fmt_uptime(seconds: float) -> str:
    s = int(seconds)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, _ = divmod(s, 60)
    if d:
        return f"{d}d{h}h"
    if h:
        return f"{h}h{m:02d}m"
    return f"{m}m"


def tail(text: str, limit: int = TAIL_CHARS) -> str:
    return text if len(text) <= limit else "…" + text[-limit:]


def _exec_dict(res: ExecResult | None) -> dict[str, Any] | None:
    if res is None:
        return None
    return {
        "exit_code": res.exit_code,
        "timed_out": res.timed_out,
        "duration": round(res.duration, 3),
        "stdout": tail(res.stdout),
        "stderr": tail(res.stderr),
    }


def report_dict(report: MachineReport, boot: BootObservation | None = None) -> dict[str, Any]:
    return {
        "machine": report.machine,
        "state": report.state.value,
        "reachable": report.reachable,
        "error": report.error,
        "boot_id": report.probe.boot_id if report.probe else None,
        "uptime_seconds": report.probe.uptime if report.probe else None,
        "new_boot": boot.new_boot if boot else None,
        "previous_boot_id": boot.previous_boot_id if boot else None,
        "exit_code": int(report.exit_code),
        "jobs": [
            {
                "name": j.job,
                "status": j.status.value,
                "satisfied": j.status.satisfied,
                "manual": j.manual,
                "reason": j.reason or None,
                "check": _exec_dict(j.check),
                "run": _exec_dict(j.run),
                "recheck": _exec_dict(j.recheck),
            }
            for j in report.jobs
        ],
    }


def print_header(report: MachineReport) -> None:
    state = report.state
    parts = [f"[bold]{escape(report.machine)}[/]", f"[{_STATE_STYLE[state]}]{state.value}[/]"]
    if report.probe:
        parts.append(f"[dim]up[/] {fmt_uptime(report.probe.uptime)}")
        parts.append(f"[dim]boot[/] {escape(report.probe.boot_id[:8])}")
    if report.failed:
        parts.append("[bold red]failures[/]")
    console.print("  ".join(parts))
    if report.error:
        console.print(f"  [red]{escape(report.error)}[/]", soft_wrap=True)


def job_line(outcome: JobOutcome) -> Table:
    t = Table.grid(padding=(0, 1))
    t.add_column(width=3)
    t.add_column(min_width=22)
    t.add_column()
    label = escape(outcome.job) + (" [dim](manual)[/]" if outcome.manual else "")
    status = outcome.status.value
    if outcome.status in (JobStatus.OK, JobStatus.RAN):
        status = "[green]" + status + "[/]"
    elif outcome.status in (JobStatus.FAILED, JobStatus.UNSATISFIED):
        status = "[red]" + status + "[/]"
    detail = status + (f" [dim]{escape(outcome.reason)}[/]" if outcome.reason else "")
    t.add_row(" " + _JOB_MARK[outcome.status], label, detail)
    return t


def print_failure_output(outcome: JobOutcome, lines: int = 8) -> None:
    """Show the tail of a failed run's output (already redacted)."""
    if outcome.status is not JobStatus.FAILED:
        return
    for name, res in (("run", outcome.run), ("recheck", outcome.recheck)):
        if res is None:
            continue
        text = (res.stderr.strip() or res.stdout.strip()).splitlines()[-lines:]
        if text:
            console.print(f"     [dim]{name} output:[/]")
            for line in text:
                console.print(f"     [dim]│[/] {escape(line)}", soft_wrap=True)


def print_boot_note(boot: BootObservation | None) -> None:
    if boot is None or not boot.new_boot:
        return
    if boot.first_seen:
        console.print("  [dim]first time seen; boot recorded[/]")
    else:
        prev = escape((boot.previous_boot_id or "")[:8])
        console.print(f"  [cyan]new boot[/] [dim]since last seen (previous {prev})[/]")


def print_report(report: MachineReport) -> None:
    print_header(report)
    for outcome in report.jobs:
        console.print(job_line(outcome))


class LiveObserver:
    """Prints progress for `fl run` as jobs execute."""

    def job_started(self, job: Job, phase: str) -> None:
        if phase == "run":
            console.print(f" [cyan]…[/] running [bold]{escape(job.name)}[/]")

    def job_finished(self, outcome: JobOutcome) -> None:
        console.print(job_line(outcome))
        print_failure_output(outcome)

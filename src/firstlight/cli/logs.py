"""`fl logs`: run history from the state database."""

from __future__ import annotations

import time
from collections import defaultdict
from typing import Annotated, Any

import typer
from rich.markup import escape
from rich.table import Table

from firstlight.cli.context import guarded, load_config, open_state
from firstlight.errors import UsageError
from firstlight.output import console, print_json
from firstlight.render import fmt_uptime
from firstlight.state import RunRecord

_STATUS_STYLE = {
    "ok": "green",
    "ran": "green",
    "failed": "red",
    "pending": "yellow",
    "would-run": "cyan",
    "skipped": "dim",
    "unsatisfied": "red",
}
_STATE_STYLE = {"ready": "green", "partial": "yellow", "pending": "yellow", "offline": "red"}


def _when(ts: float | None) -> str:
    if ts is None:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def _summary(run: RunRecord) -> str:
    by_status: dict[str, list[str]] = defaultdict(list)
    for j in run.jobs:
        by_status[j["status"]].append(j["job"])
    parts = []
    for status in ("failed", "ran", "would-run", "pending", "skipped"):
        if names := by_status.get(status):
            style = _STATUS_STYLE[status]
            parts.append(f"[{style}]{status}[/]: {escape(', '.join(names))}")
    if not parts:
        return "[green]nothing to do[/]" if run.jobs else "[dim]no jobs[/]"
    return " · ".join(parts)


def _print_tails(row: dict[str, Any], lines: int = 10) -> None:
    for stream in ("stderr_tail", "stdout_tail"):
        text = (row.get(stream) or "").strip()
        if not text:
            continue
        console.print(f"      [dim]{stream.removesuffix('_tail')}:[/]")
        for line in text.splitlines()[-lines:]:
            console.print(f"      [dim]│[/] {escape(line)}", soft_wrap=True)


def _run_dict(run: RunRecord) -> dict[str, Any]:
    return {
        "id": run.id,
        "machine": run.machine,
        "boot_id": run.boot_id,
        "trigger": run.trigger,
        "dry_run": run.dry_run,
        "started_at": run.started_at,
        "finished_at": run.finished_at,
        "state": run.state,
        "exit_code": run.exit_code,
        "error": run.error,
        "jobs": [
            {k: v for k, v in j.items() if k not in ("id", "run_id", "machine")} for j in run.jobs
        ],
    }


@guarded
def logs(
    machine: Annotated[str, typer.Argument(help="Machine name.")],
    job: Annotated[str | None, typer.Argument(help="Only this job's history.")] = None,
    limit: Annotated[int, typer.Option("--limit", "-n", min=1, help="Entries to show.")] = 20,
    verbose: Annotated[
        bool, typer.Option("--verbose", "-v", help="Show per-job detail and output tails.")
    ] = False,
    json_out: Annotated[bool, typer.Option("--json", help="Machine-readable output.")] = False,
) -> None:
    """Show recent run history for a machine, or for one of its jobs."""
    config = load_config()
    db = open_state(required=True)
    assert db is not None  # noqa: S101 - required=True raises instead
    with db:
        known = machine in config.machines or db.machine_state(machine) is not None
        if not known and not db.runs(machine, 1):
            raise UsageError(f"no machine named {machine!r} and no history for it")
        if job is not None:
            _job_logs(db.job_history(machine, job, limit), machine, job, verbose, json_out)
            return
        runs = db.runs(machine, limit)
        if json_out:
            print_json(
                {
                    "machine": machine,
                    "state": db.machine_state(machine),
                    "boots": db.boots(machine, 5),
                    "runs": [_run_dict(r) for r in runs],
                }
            )
            return
        _print_machine_header(machine, db.machine_state(machine), db.boots(machine, 1))
    if not runs:
        console.print("[dim]no runs recorded yet[/]")
        return
    table = Table(box=None, header_style="bold", pad_edge=False)
    for col in ("when", "trigger", "boot", "result", "took", "jobs"):
        table.add_column(col, overflow="fold")
    for run in runs:
        style = "red" if run.exit_code == 1 else _STATE_STYLE.get(run.state, "")
        result = f"[{style}]{'failed' if run.exit_code == 1 else run.state}[/]"
        table.add_row(
            _when(run.started_at),
            run.trigger + (" [dim](dry)[/]" if run.dry_run else ""),
            escape((run.boot_id or "-")[:8]),
            result,
            f"{run.finished_at - run.started_at:.1f}s",
            _summary(run) + (f"\n[red]{escape(run.error)}[/]" if run.error else ""),
        )
    console.print(table)
    if verbose:
        for run in runs:
            console.print(f"\n[bold]{_when(run.started_at)}[/] [dim]run #{run.id}[/]")
            for j in run.jobs:
                status = j["status"]
                reason = f" [dim]{escape(j['reason'])}[/]" if j["reason"] else ""
                style = _STATUS_STYLE.get(status, "")
                console.print(f"  {escape(j['job'])}: [{style}]{status}[/]{reason}")
                _print_tails(j)


def _print_machine_header(
    machine: str, state: dict[str, Any] | None, boots: list[dict[str, Any]]
) -> None:
    if state is None:
        console.print(f"[bold]{escape(machine)}[/] [dim]never seen[/]")
        return
    st = state["state"]
    parts = [f"[bold]{escape(machine)}[/]", f"[{_STATE_STYLE.get(st, '')}]{st}[/]"]
    parts.append(f"[dim]last seen[/] {_when(state['last_seen_at'])}")
    if boots:
        b = boots[0]
        parts.append(f"[dim]boot[/] {escape(b['boot_id'][:8])}")
        if b["booted_at"]:
            parts.append(f"[dim]booted[/] {_when(b['booted_at'])}")
        if b["ready_at"] and b["booted_at"]:
            parts.append(f"[dim]ready after[/] {fmt_uptime(b['ready_at'] - b['booted_at'])}")
    console.print("  ".join(parts))
    if state["error"]:
        console.print(f"  [red]{escape(state['error'])}[/]", soft_wrap=True)


def _job_logs(
    rows: list[dict[str, Any]], machine: str, job: str, verbose: bool, json_out: bool
) -> None:
    if json_out:
        print_json([{k: v for k, v in r.items() if k not in ("id", "run_id")} for r in rows])
        return
    if not rows:
        console.print(f"[dim]no history for {escape(machine)}/{escape(job)}[/]")
        return
    table = Table(box=None, header_style="bold", pad_edge=False)
    for col in ("when", "trigger", "boot", "status", "run exit", "took", "reason"):
        table.add_column(col, overflow="fold")
    for r in rows:
        status = r["status"]
        exit_text = "-"
        if r["run_timed_out"]:
            exit_text = "timeout"
        elif r["run_exit"] is not None:
            exit_text = str(r["run_exit"])
        table.add_row(
            _when(r["started_at"]),
            r["trigger"] + (" [dim](dry)[/]" if r["dry_run"] else ""),
            escape((r["boot_id"] or "-")[:8]),
            f"[{_STATUS_STYLE.get(status, '')}]{status}[/]",
            exit_text,
            f"{r['run_duration']:.1f}s" if r["run_duration"] is not None else "-",
            escape(r["reason"] or ""),
        )
    console.print(table)
    # By default, only the output of the most recent failure.
    shown = rows if verbose else [r for r in rows if r["status"] == "failed"][:1]
    for r in shown:
        if r.get("stdout_tail") or r.get("stderr_tail"):
            console.print(f"\n[bold]{_when(r['started_at'])}[/] output:")
            _print_tails(r)

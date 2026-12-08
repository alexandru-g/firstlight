"""`fl status` and `fl run`."""

from __future__ import annotations

import asyncio
import sys
import time
from typing import Annotated

import typer
from rich.markup import escape

from firstlight.cli.context import STATE, guarded, load_config, open_state
from firstlight.cli.logs import logs
from firstlight.cli.watch import watch
from firstlight.config import Config, Job, Machine
from firstlight.engine import Engine, MachineReport, RunOptions, worst_exit_code
from firstlight.errors import UsageError
from firstlight.lock import machine_lock
from firstlight.output import console, print_json
from firstlight.render import (
    LiveObserver,
    print_boot_note,
    print_header,
    print_report,
    report_dict,
)
from firstlight.secrets import SecretResolver

JsonOpt = Annotated[bool, typer.Option("--json", help="Machine-readable output.")]


def _machine(config: Config, name: str) -> Machine:
    try:
        return config.machine(name)
    except KeyError:
        raise UsageError(f"no machine named {name!r}") from None


def _interactive() -> bool:
    return sys.stdin.isatty()


def register(app: typer.Typer) -> None:
    app.command("status")(status)
    app.command("run")(run)
    app.command("logs")(logs)
    app.command("watch")(watch)


@guarded
def status(
    machine: Annotated[
        str | None, typer.Argument(help="Machine name; default: every enabled machine.")
    ] = None,
    json_out: JsonOpt = False,
) -> None:
    """Evaluate checks and show each machine's state (read-only).

    Exit code: 0 ready, 3 partial, 4 pending, 5 offline (worst across machines).
    """
    config = load_config()
    if machine is not None:
        machines = [_machine(config, machine)]
    else:
        machines = [m for m in config.machines.values() if m.enabled]
    if not machines:
        if json_out:
            print_json([])
        else:
            console.print("no enabled machines; add one with [bold]fl machine add[/]")
        return
    engine = Engine(STATE.connector(), config.settings, SecretResolver(interactive=False))

    async def evaluate_all() -> list[MachineReport]:
        return list(await asyncio.gather(*(engine.status(m) for m in machines)))

    reports = asyncio.run(evaluate_all())
    boots = {}
    if db := open_state():
        with db:
            boots = {r.machine: db.observe(r) for r in reports}
    if json_out:
        print_json([report_dict(r, boots.get(r.machine)) for r in reports])
    else:
        for i, r in enumerate(reports):
            if i:
                console.print()
            print_report(r)
            print_boot_note(boots.get(r.machine))
    raise typer.Exit(worst_exit_code(r.exit_code for r in reports))


@guarded
def run(
    machine: Annotated[str, typer.Argument(help="Machine name.")],
    dry_run: Annotated[
        bool, typer.Option("--dry-run", "-n", help="Evaluate checks; show what would run.")
    ] = False,
    only: Annotated[
        list[str] | None, typer.Option("--only", help="Run only these jobs (repeatable).")
    ] = None,
    force: Annotated[
        list[str] | None,
        typer.Option("--force", help="Run these jobs even if their check passes (repeatable)."),
    ] = None,
    yes: Annotated[
        bool, typer.Option("--yes", "-y", help="Include manual jobs without prompting.")
    ] = False,
    json_out: JsonOpt = False,
) -> None:
    """Run the jobs whose checks fail, in dependency order, re-checking each one.

    Exit code: 0 ready, 1 a job failed, 3 partial, 4 pending, 5 offline.
    """
    config = load_config()
    m = _machine(config, machine)
    names = {j.name for j in m.jobs}
    for opt, values in (("--only", only), ("--force", force)):
        unknown = sorted(set(values or ()) - names)
        if unknown:
            raise UsageError(f"{opt}: {machine} has no job(s) {', '.join(unknown)}")

    raise typer.Exit(
        bootstrap(config, m, dry_run=dry_run, only=only, force=force, yes=yes, json_out=json_out)
    )


def bootstrap(
    config: Config,
    m: Machine,
    *,
    dry_run: bool = False,
    only: list[str] | None = None,
    force: list[str] | None = None,
    yes: bool = False,
    json_out: bool = False,
    trigger: str = "cli",
) -> int:
    """The `fl run` path, shared with `fl wake`. Returns the exit code."""
    machine = m.name
    interactive = _interactive() and not json_out

    async def confirm(job: Job) -> bool:
        desc = f" ({job.description})" if job.description else ""
        return await asyncio.to_thread(
            typer.confirm, f"Run manual job {job.name}{desc} on {machine}?", default=False, err=True
        )

    opts = RunOptions(
        dry_run=dry_run,
        only=frozenset(only) if only else None,
        force=frozenset(force or ()),
        include_manual=yes,
        confirm=confirm if interactive and not yes else None,
    )
    resolver = SecretResolver(interactive=interactive)
    observer = None if json_out else LiveObserver()
    engine = Engine(STATE.connector(), config.settings, resolver, observer)

    if not json_out:
        verb = "dry run for" if dry_run else "bootstrapping"
        where = "local" if m.local else m.host
        console.print(f"[dim]{verb}[/] [bold]{escape(m.name)}[/] [dim]({escape(where)})[/]")

    started = time.time()
    if dry_run:
        report = asyncio.run(engine.run(m, opts))
    else:
        with machine_lock(m.name, wait=5):
            report = asyncio.run(engine.run(m, opts))

    boot = None
    if db := open_state():
        with db:
            boot = db.observe(report)
            db.record_run(
                report,
                trigger=trigger,
                started_at=started,
                dry_run=dry_run,
                redact=resolver.redactor,
            )
            db.prune(config.settings.history_days)

    if json_out:
        print_json(report_dict(report, boot))
    else:
        console.print()
        print_header(report)
        print_boot_note(boot)
    return int(report.exit_code)

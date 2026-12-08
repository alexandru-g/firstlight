"""`fl job ...` commands."""

from __future__ import annotations

from typing import Annotated

import typer
from rich.markup import escape
from rich.table import Table

from firstlight.cli.context import editing, guarded, load_config
from firstlight.config import JobMode
from firstlight.config import store as cfgstore
from firstlight.dag import topo_order
from firstlight.errors import UsageError
from firstlight.output import console, print_json

app = typer.Typer(help="Manage a machine's jobs.", no_args_is_help=True)


def _split(values: list[str] | None) -> list[str]:
    """Accept both `--after a --after b` and `--after a,b`."""
    out: list[str] = []
    for v in values or []:
        out.extend(x.strip() for x in v.split(",") if x.strip())
    return out


@app.command("add")
@guarded
def add(
    machine: Annotated[str, typer.Argument(help="Machine name.")],
    name: Annotated[str, typer.Argument(help="Job name.")],
    check: Annotated[str, typer.Option(help="Shell command; exit 0 means already satisfied.")],
    run: Annotated[str, typer.Option(help="Shell command that makes the check pass.")],
    after: Annotated[
        list[str] | None, typer.Option(help="Run after these jobs (repeat or comma-separate).")
    ] = None,
    mode: Annotated[JobMode, typer.Option(help="auto: daemon may run it; manual: ask first.")] = (
        JobMode.AUTO
    ),
    secret: Annotated[
        str | None, typer.Option(help="Secret reference: 'cmd:<command>', 'env:<VAR>', 'prompt'.")
    ] = None,
    timeout: Annotated[float | None, typer.Option(help="Run timeout in seconds.", min=0.1)] = None,
    description: Annotated[str | None, typer.Option(help="Free-text description.")] = None,
) -> None:
    """Add a job to a machine."""
    with editing() as doc:
        cfgstore.add_job(
            doc,
            machine,
            {
                "name": name,
                "check": check,
                "run": run,
                "after": _split(after),
                "mode": mode.value,
                "secret": secret,
                "timeout": timeout,
                "description": description,
            },
        )
    console.print(f"added job [bold]{escape(name)}[/] to [bold]{escape(machine)}[/]")


@app.command("rm")
@guarded
def rm(
    machine: Annotated[str, typer.Argument(help="Machine name.")],
    name: Annotated[str, typer.Argument(help="Job name.")],
) -> None:
    """Remove a job from a machine."""
    with editing() as doc:
        cfgstore.remove_job(doc, machine, name)
    console.print(f"removed job [bold]{escape(name)}[/] from [bold]{escape(machine)}[/]")


@app.command("ls")
@guarded
def ls(
    machine: Annotated[str, typer.Argument(help="Machine name.")],
    json_out: Annotated[bool, typer.Option("--json", help="Machine-readable output.")] = False,
) -> None:
    """List a machine's jobs in run order."""
    config = load_config()
    if machine not in config.machines:
        raise UsageError(f"no machine named {machine!r}")
    m = config.machines[machine]
    jobs = [m.job(n) for n in topo_order(m.deps)]
    if json_out:
        print_json(
            [
                {
                    "name": j.name,
                    "mode": j.mode.value,
                    "after": list(j.after),
                    "check": j.check,
                    "run": j.run,
                    "secret": str(j.secret) if j.secret else None,
                    "timeout": j.timeout,
                    "description": j.description,
                }
                for j in jobs
            ]
        )
        return
    if not jobs:
        console.print(f"{escape(machine)} has no jobs; add one with [bold]fl job add[/]")
        return
    table = Table(box=None, header_style="bold")
    for col in ("#", "job", "mode", "after", "secret", "check / run"):
        table.add_column(col, overflow="fold")
    for i, j in enumerate(jobs, 1):
        table.add_row(
            str(i),
            escape(j.name),
            "[yellow]manual[/]" if j.manual else "auto",
            escape(", ".join(j.after) or "-"),
            escape(j.secret.kind if j.secret else "-"),
            f"[dim]check[/] {escape(j.check)}\n[dim]run[/]   {escape(j.run)}",
        )
    console.print(table)

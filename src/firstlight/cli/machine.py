"""`fl machine ...` commands."""

from __future__ import annotations

from typing import Annotated

import typer
from rich.markup import escape
from rich.table import Table

from firstlight.cli.context import editing, guarded, load_config
from firstlight.config import store as cfgstore
from firstlight.errors import UsageError
from firstlight.output import console, print_json

app = typer.Typer(help="Manage machines.", no_args_is_help=True)


@app.command("add")
@guarded
def add(
    name: Annotated[str, typer.Argument(help="Machine name, e.g. 'server'.")],
    host: Annotated[str | None, typer.Option(help="SSH hostname (e.g. a Tailscale name).")] = None,
    user: Annotated[str | None, typer.Option(help="SSH user.")] = None,
    local: Annotated[
        bool,
        typer.Option("--local", help="This host: run jobs directly as you, without SSH."),
    ] = False,
    port: Annotated[int | None, typer.Option(help="SSH port.", min=1, max=65535)] = None,
    identity: Annotated[str | None, typer.Option(help="SSH private key path.")] = None,
    mac: Annotated[str | None, typer.Option(help="MAC address for Wake-on-LAN.")] = None,
    wake_via: Annotated[
        str | None, typer.Option(help="Send WoL packets from this machine over SSH.")
    ] = None,
    wake_broadcast: Annotated[
        str | None, typer.Option(help="Broadcast address for WoL (default 255.255.255.255).")
    ] = None,
    disabled: Annotated[bool, typer.Option("--disabled", help="Add it disabled.")] = False,
) -> None:
    """Add a machine to the config: remote (--host, --user) or this host (--local)."""
    if not local and (host is None or user is None):
        raise UsageError("--host and --user are required (or use --local for this host)")
    with editing() as doc:
        cfgstore.add_machine(
            doc,
            name,
            {
                "local": local,
                "host": host,
                "user": user,
                "port": port,
                "identity": identity,
                "mac": mac,
                "wake_via": wake_via,
                "wake_broadcast": wake_broadcast,
                "enabled": not disabled,
            },
        )
    console.print(f"added machine [bold]{escape(name)}[/]")


@app.command("rm")
@guarded
def rm(name: Annotated[str, typer.Argument(help="Machine name.")]) -> None:
    """Remove a machine and all its jobs from the config."""
    with editing() as doc:
        cfgstore.remove_machine(doc, name)
    console.print(f"removed machine [bold]{escape(name)}[/]")


@app.command("enable")
@guarded
def enable(name: Annotated[str, typer.Argument(help="Machine name.")]) -> None:
    """Enable a machine (watched by `fl watch`)."""
    with editing() as doc:
        cfgstore.set_enabled(doc, name, True)
    console.print(f"enabled [bold]{escape(name)}[/]")


@app.command("disable")
@guarded
def disable(name: Annotated[str, typer.Argument(help="Machine name.")]) -> None:
    """Disable a machine (ignored by `fl watch`)."""
    with editing() as doc:
        cfgstore.set_enabled(doc, name, False)
    console.print(f"disabled [bold]{escape(name)}[/]")


@app.command("ls")
@guarded
def ls(json_out: Annotated[bool, typer.Option("--json", help="Machine-readable output.")] = False):
    """List machines."""
    config = load_config()
    if json_out:
        print_json(
            [
                {
                    "name": m.name,
                    "local": m.local,
                    "host": m.host,
                    "user": m.user or None,
                    "port": m.port,
                    "identity": m.identity,
                    "mac": m.mac,
                    "enabled": m.enabled,
                    "wake_via": m.wake_via,
                    "jobs": [j.name for j in m.jobs],
                }
                for m in config.machines.values()
            ]
        )
        return
    if not config.machines:
        console.print("no machines yet; add one with [bold]fl machine add[/]")
        return
    table = Table(box=None, header_style="bold")
    for col in ("name", "target", "mac", "enabled", "jobs"):
        table.add_column(col)
    for m in config.machines.values():
        target = "local" if m.local else f"{m.user}@{m.host}" + (f":{m.port}" if m.port else "")
        table.add_row(
            escape(m.name),
            escape(target),
            escape(m.mac or "-"),
            "yes" if m.enabled else "[dim]no[/]",
            str(len(m.jobs)),
        )
    console.print(table)

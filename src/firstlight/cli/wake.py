"""`fl wake`: Wake-on-LAN, wait for SSH, then bootstrap."""

from __future__ import annotations

import asyncio
from typing import Annotated

import typer
from rich.markup import escape

from firstlight import wol
from firstlight.cli.context import STATE, guarded, load_config
from firstlight.cli.ops import _machine, bootstrap
from firstlight.errors import ExitCode, UsageError
from firstlight.output import console
from firstlight.render import fmt_uptime


@guarded
def wake(
    machine: Annotated[str, typer.Argument(help="Machine name.")],
    timeout: Annotated[
        float, typer.Option("--timeout", "-t", min=1, help="Seconds to wait for SSH.")
    ] = 300,
    no_run: Annotated[
        bool, typer.Option("--no-run", help="Only wake and wait; don't run jobs.")
    ] = False,
    yes: Annotated[
        bool, typer.Option("--yes", "-y", help="Include manual jobs without prompting.")
    ] = False,
) -> None:
    """Send a Wake-on-LAN packet, wait for SSH, then run the machine's jobs.

    If the machine already answers on SSH, no packet is sent. Exit codes as for
    `fl run`; 5 if it doesn't come up within --timeout.
    """
    config = load_config()
    m = _machine(config, machine)
    if not m.mac:
        raise UsageError(
            f"{machine} has no 'mac'; add one with `fl machine add ... --mac` or edit the config"
        )
    settings = config.settings
    connector = STATE.connector()

    async def wake_and_wait() -> wol.Probe | None:
        if (p := await wol.try_probe(m, connector, settings)) is not None:
            console.print(f"[bold]{escape(m.name)}[/] is already up ({fmt_uptime(p.uptime)})")
            return p
        broadcast = m.wake_broadcast or wol.DEFAULT_BROADCAST
        if m.wake_via:
            relay = _machine(config, m.wake_via)
            await wol.send_via(relay, m.mac, broadcast, connector, settings)
            console.print(
                f"sent magic packet for {escape(m.mac)} via [bold]{escape(relay.name)}[/]"
            )
        else:
            wol.send_local(m.mac, broadcast)
            console.print(f"sent magic packet for {escape(m.mac)} to {escape(broadcast)}")
        with console.status(f"waiting for {escape(m.name)} to answer on SSH…"):
            p = await wol.wait_for_ssh(m, connector, settings, timeout)
        if p is not None:
            console.print(f"[bold]{escape(m.name)}[/] is up (boot {escape(p.boot_id[:8])})")
        return p

    probe = asyncio.run(wake_and_wait())
    if probe is None:
        console.print(f"[red]{escape(m.name)} did not come up within {timeout:g}s[/]")
        raise typer.Exit(ExitCode.OFFLINE)
    if no_run:
        return
    console.print()
    raise typer.Exit(bootstrap(config, m, yes=yes, trigger="wake"))

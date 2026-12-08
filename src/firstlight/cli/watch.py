"""`fl watch`: run the polling daemon."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from importlib import resources
from pathlib import Path
from typing import Annotated

import typer

from firstlight.cli.context import STATE, guarded, load_config, open_state
from firstlight.output import console
from firstlight.watch import Watcher, setup_logging

DEFAULT_EXEC = "%h/.local/bin/fl"


def unit_text(executable: str | None = None) -> str:
    text = resources.files("firstlight").joinpath("data/firstlight-watch.service").read_text()
    if executable and executable != str(Path.home() / ".local/bin/fl"):
        text = text.replace(f"ExecStart={DEFAULT_EXEC} ", f"ExecStart={executable} ")
    return text


@guarded
def watch(
    once: Annotated[
        bool, typer.Option("--once", help="Poll every enabled machine once, then exit.")
    ] = False,
    log_level: Annotated[
        str, typer.Option("--log-level", help="debug, info, warning or error.")
    ] = "info",
    print_unit: Annotated[
        bool, typer.Option("--print-unit", help="Print a systemd user unit for this install.")
    ] = False,
) -> None:
    """Long-running daemon: detect boots, run auto jobs, notify about the rest.

    Polls each enabled machine every poll_interval seconds and reloads the config
    when the file changes. Manual jobs are never run; you get a notification instead.
    """
    if print_unit:
        # Keep symlinks (~/.local/bin/fl -> uv's tool dir): the link is the stable path.
        exe = Path(os.path.abspath(sys.argv[0])) if Path(sys.argv[0]).name == "fl" else None
        console.print(unit_text(str(exe) if exe else None), end="", markup=False, highlight=False)
        return
    setup_logging(log_level)
    load_config()  # fail fast (exit 2) on an invalid config
    db = open_state(required=True)
    assert db is not None  # noqa: S101 - required=True raises instead

    async def main() -> int:
        # --once must not touch status.json: a running daemon owns it.
        watcher = Watcher(STATE.store.path, load_config, STATE.connector(), db, publish=not once)
        if once:
            try:
                reports = await watcher.run_once()
            finally:
                await watcher.aclose()
            return 0 if all(r.state.value == "ready" for r in reports) else 3
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        await watcher.serve(stop)
        return 0

    with db:
        code = asyncio.run(main())
    raise typer.Exit(code)

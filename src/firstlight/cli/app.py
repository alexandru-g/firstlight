"""The `fl` command-line entry point."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from firstlight import __version__
from firstlight.cli import job, machine, ops, wake
from firstlight.cli.context import STATE, guarded, load_config
from firstlight.output import console
from firstlight.paths import CONFIG_ENV

app = typer.Typer(
    name="fl",
    help="firstlight: track and run post-boot tasks on homelab machines.",
    no_args_is_help=True,
    # Never render local variables in tracebacks: they may hold secret values.
    pretty_exceptions_show_locals=False,
    context_settings={"help_option_names": ["-h", "--help"]},
)
app.add_typer(machine.app, name="machine")
app.add_typer(job.app, name="job")
ops.register(app)
app.command("wake")(wake.wake)

config_app = typer.Typer(help="Inspect the config file.", no_args_is_help=True)
app.add_typer(config_app, name="config")


def _version(value: bool) -> None:
    if value:
        console.print(f"firstlight {__version__}")
        raise typer.Exit()


@app.callback()
def root(
    config: Annotated[
        Path | None,
        typer.Option(
            "--config",
            "-c",
            envvar=CONFIG_ENV,
            help="Config file (default ~/.config/firstlight/config.yaml).",
            show_default=False,
        ),
    ] = None,
    version: Annotated[
        bool | None,
        typer.Option("--version", callback=_version, is_eager=True, help="Show version."),
    ] = None,
) -> None:
    STATE.config_path = config.expanduser() if config else None


@config_app.command("validate")
@guarded
def validate() -> None:
    """Validate the config file; exit 2 if it is invalid."""
    cfg = load_config()
    jobs = sum(len(m.jobs) for m in cfg.machines.values())
    console.print(
        f"[green]ok[/] {STATE.store.path}: {len(cfg.machines)} machine(s), {jobs} job(s), "
        f"{len(cfg.notifiers)} notifier(s)"
    )


@config_app.command("path")
def path() -> None:
    """Print the config file path in use."""
    console.print(str(STATE.store.path))


def main() -> None:
    app()

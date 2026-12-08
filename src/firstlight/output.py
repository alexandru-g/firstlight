"""Shared rich consoles and small rendering helpers."""

from __future__ import annotations

import json
import sys
from typing import Any

from rich.console import Console

console = Console(highlight=False)
err = Console(stderr=True, highlight=False)


def print_json(data: Any) -> None:
    """Plain JSON on stdout (no rich markup), for scripting."""
    sys.stdout.write(json.dumps(data, indent=2, default=str) + "\n")
    sys.stdout.flush()


def error(msg: str) -> None:
    err.print(f"[bold red]error:[/] {msg}", markup=True, soft_wrap=True)


def warn(msg: str) -> None:
    err.print(f"[yellow]warning:[/] {msg}", soft_wrap=True)

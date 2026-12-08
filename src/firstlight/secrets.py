"""Secret references and providers.

A *reference* (``cmd:op read op://vault/item/password``, ``env:VAR``, ``prompt``)
lives in the config. The *value* is resolved on the controller at run time, held
only in memory as a `Secret`, and is never written to config, SQLite or logs.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from typing import Literal

SecretKind = Literal["cmd", "env", "prompt"]

_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class SecretRef:
    kind: SecretKind
    arg: str = ""

    @property
    def interactive(self) -> bool:
        return self.kind == "prompt"

    def __str__(self) -> str:
        if self.kind == "prompt":
            return f"prompt:{self.arg}" if self.arg else "prompt"
        return f"{self.kind}:{self.arg}"


def parse_secret_ref(text: str) -> SecretRef:
    """Parse a reference string; raises ValueError with a user-facing message."""
    text = text.strip()
    if text == "prompt":
        return SecretRef("prompt")
    kind, sep, arg = text.partition(":")
    if not sep or kind not in ("cmd", "env", "prompt"):
        raise ValueError(
            f"unknown secret reference {text!r}; expected 'cmd:<command>', 'env:<VAR>' or 'prompt'"
        )
    arg = arg.strip()
    if kind == "cmd":
        if not arg:
            raise ValueError("'cmd:' secret needs a command")
        try:
            argv = shlex.split(arg)
        except ValueError as e:
            raise ValueError(f"'cmd:' secret command cannot be parsed: {e}") from None
        if not argv:
            raise ValueError("'cmd:' secret needs a command")
    elif kind == "env" and not _ENV_NAME.match(arg):
        raise ValueError(f"'env:' secret needs a variable name, got {arg!r}")
    return SecretRef(kind, arg)  # type: ignore[arg-type]

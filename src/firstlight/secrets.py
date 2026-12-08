"""Secret references and providers.

A *reference* (``cmd:op read op://vault/item/password``, ``env:VAR``, ``prompt``)
lives in the config. The *value* is resolved on the controller at run time, held
only in memory as a `Secret`, and is never written to config, SQLite or logs.
"""

from __future__ import annotations

import asyncio
import getpass
import os
import re
import shlex
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal

from firstlight.errors import FirstlightError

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


# --------------------------------------------------------------------------- values


class SecretError(FirstlightError):
    """A secret could not be resolved. The message never contains a secret value."""


class Secret:
    """A resolved secret value. Prints as `***` so it can't leak through repr or logs."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret(***)"

    __str__ = __repr__

    def __reduce__(self):  # refuse pickling, which would serialize the value
        raise TypeError("Secret cannot be pickled")


REDACTED = "***"


class Redactor:
    """Scrubs every secret value seen in this process from text before it is shown or stored."""

    def __init__(self) -> None:
        self._values: set[str] = set()

    def add(self, value: str) -> None:
        for candidate in (value, value.strip(), *value.splitlines()):
            candidate = candidate.strip()
            if candidate:
                self._values.add(candidate)

    def __call__(self, text: str) -> str:
        if not text or not self._values:
            return text
        for value in sorted(self._values, key=len, reverse=True):
            text = text.replace(value, REDACTED)
        return text

    def __bool__(self) -> bool:
        return bool(self._values)


PromptFn = Callable[[str], str]


class SecretResolver:
    """Resolves references on the controller. Values are kept only in memory."""

    def __init__(
        self,
        *,
        interactive: bool,
        prompt: PromptFn = getpass.getpass,
        env: Mapping[str, str] | None = None,
        cmd_timeout: float = 60.0,
        redactor: Redactor | None = None,
    ) -> None:
        self.interactive = interactive
        self._prompt = prompt
        self._env = env if env is not None else os.environ
        self._cmd_timeout = cmd_timeout
        self.redactor = redactor or Redactor()

    async def resolve(self, ref: SecretRef, label: str) -> Secret:
        if ref.kind == "env":
            value = self._env.get(ref.arg)
            if not value:
                raise SecretError(f"{label}: environment variable {ref.arg} is not set or empty")
        elif ref.kind == "cmd":
            value = await self._run_cmd(ref.arg, label)
        else:
            if not self.interactive:
                raise SecretError(f"{label}: 'prompt' secret needs an interactive terminal")
            question = f"{ref.arg or label}: "
            value = await asyncio.to_thread(self._prompt, question)
            if not value:
                raise SecretError(f"{label}: empty secret entered")
        self.redactor.add(value)
        return Secret(value)

    async def _run_cmd(self, command: str, label: str) -> str:
        argv = shlex.split(command)
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as e:
            raise SecretError(
                f"{label}: cannot run secret command {argv[0]!r}: {e.strerror}"
            ) from None
        try:
            out, err = await asyncio.wait_for(proc.communicate(), self._cmd_timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise SecretError(
                f"{label}: secret command {argv[0]!r} timed out after {self._cmd_timeout:g}s"
            ) from None
        value = out.decode("utf-8", "replace")
        # Only the trailing line break belongs to the command, not to the secret.
        value = value.removesuffix("\n").removesuffix("\r")
        if proc.returncode != 0:
            # The command failed, so stdout is not a secret we trust; still never echo it.
            hint = err.decode("utf-8", "replace").strip().splitlines()
            tail = f": {hint[-1][:200]}" if hint else ""
            raise SecretError(f"{label}: secret command {argv[0]!r} exited {proc.returncode}{tail}")
        if not value:
            raise SecretError(f"{label}: secret command {argv[0]!r} printed nothing")
        return value

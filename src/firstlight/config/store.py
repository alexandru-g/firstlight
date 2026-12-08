"""Load and save the YAML config, preserving comments and layout.

The CLI edits the round-trip document (ruamel `CommentedMap`) rather than the
typed model, so hand-written comments and ordering survive `fl machine add` etc.
Every save validates the whole document first and writes atomically.
"""

from __future__ import annotations

import io
import os
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.error import YAMLError
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

from firstlight.config.model import Config, parse_config
from firstlight.errors import ConfigError, UsageError

NEW_FILE_HEADER = (
    "firstlight config. Docs: https://github.com/alexandru-g/firstlight#configuration\n"
    "Edit by hand or with `fl machine ...` / `fl job ...`; comments are preserved."
)


def _yaml() -> YAML:
    y = YAML(typ="rt")
    y.indent(mapping=2, sequence=4, offset=2)
    y.preserve_quotes = True
    y.width = 4096  # never fold long shell commands
    return y


class ConfigStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    # ----------------------------------------------------------------- read

    def load_raw(self) -> CommentedMap:
        if not self.path.exists():
            doc = CommentedMap()
            doc.yaml_set_start_comment(NEW_FILE_HEADER)
            doc["machines"] = CommentedMap()
            return doc
        try:
            text = self.path.read_text(encoding="utf-8")
        except OSError as e:
            raise ConfigError([f"cannot read: {e.strerror}"], str(self.path)) from None
        try:
            doc = _yaml().load(text)
        except YAMLError as e:
            raise ConfigError([f"YAML syntax error: {e}"], str(self.path)) from None
        if doc is None:
            doc = CommentedMap()
        if not isinstance(doc, CommentedMap):
            raise ConfigError(["top level must be a mapping"], str(self.path))
        return doc

    def load(self) -> Config:
        return parse_config(self.load_raw(), str(self.path))

    # ----------------------------------------------------------------- write

    def save(self, doc: CommentedMap) -> Config:
        config = parse_config(doc, str(self.path))  # refuse to write an invalid file
        buf = io.StringIO()
        _yaml().dump(doc, buf)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        mode = self.path.stat().st_mode & 0o777 if self.path.exists() else 0o600
        fd, tmp = tempfile.mkstemp(prefix=".config.", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(buf.getvalue())
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, mode)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return config


# --------------------------------------------------------------------------- mutations


def _machines(doc: CommentedMap) -> CommentedMap:
    machines = doc.get("machines")
    if machines is None:
        machines = doc["machines"] = CommentedMap()
    if not isinstance(machines, CommentedMap):
        raise UsageError("'machines' in the config is not a mapping; fix the file by hand")
    return machines


def _machine(doc: CommentedMap, name: str) -> CommentedMap:
    machines = _machines(doc)
    if name not in machines:
        raise UsageError(f"no machine named {name!r}")
    return machines[name]


def _flow_list(items: Iterable[str]) -> CommentedSeq:
    seq = CommentedSeq(items)
    seq.fa.set_flow_style()
    return seq


def _clean_num(v: float) -> int | float:
    return int(v) if float(v).is_integer() else v


def add_machine(doc: CommentedMap, name: str, fields: dict[str, Any]) -> None:
    machines = _machines(doc)
    if name in machines:
        raise UsageError(f"machine {name!r} already exists")
    m = CommentedMap()
    if fields.get("local"):
        m["local"] = True
    for key in ("host", "user", "port", "identity", "mac", "wake_via", "wake_broadcast"):
        if fields.get(key) is not None:
            m[key] = fields[key]
    if "mac" in m:  # quoted, so YAML 1.1 readers don't parse 00:11:22:... as base-60
        m["mac"] = DoubleQuotedScalarString(m["mac"])
    if fields.get("enabled") is False:
        m["enabled"] = False
    m["jobs"] = CommentedSeq()
    machines[name] = m


def remove_machine(doc: CommentedMap, name: str) -> None:
    machines = _machines(doc)
    if name not in machines:
        raise UsageError(f"no machine named {name!r}")
    users = [
        n
        for n, m in machines.items()
        if n != name and isinstance(m, dict) and m.get("wake_via") == name
    ]
    if users:
        raise UsageError(
            f"machine {name!r} is the wake relay for {', '.join(users)}; change that first"
        )
    del machines[name]


def set_enabled(doc: CommentedMap, name: str, enabled: bool) -> None:
    m = _machine(doc, name)
    if enabled:
        m.pop("enabled", None)  # default is enabled
    else:
        m["enabled"] = False


def add_job(doc: CommentedMap, machine: str, job: dict[str, Any]) -> None:
    m = _machine(doc, machine)
    jobs = m.get("jobs")
    if jobs is None:
        jobs = m["jobs"] = CommentedSeq()
    if any(isinstance(j, dict) and j.get("name") == job["name"] for j in jobs):
        raise UsageError(f"machine {machine!r} already has a job named {job['name']!r}")
    entry = CommentedMap()
    entry["name"] = job["name"]
    if job.get("description"):
        entry["description"] = job["description"]
    if job.get("after"):
        entry["after"] = _flow_list(job["after"])
    entry["check"] = job["check"]
    entry["run"] = job["run"]
    if job.get("secret"):
        entry["secret"] = job["secret"]
    entry["mode"] = str(job.get("mode") or "auto")
    if job.get("timeout") is not None:
        entry["timeout"] = _clean_num(job["timeout"])
    jobs.append(entry)


def remove_job(doc: CommentedMap, machine: str, name: str) -> None:
    m = _machine(doc, machine)
    jobs = m.get("jobs") or []
    idx = next(
        (i for i, j in enumerate(jobs) if isinstance(j, dict) and j.get("name") == name), None
    )
    if idx is None:
        raise UsageError(f"machine {machine!r} has no job named {name!r}")
    dependents = [
        j.get("name")
        for j in jobs
        if isinstance(j, dict) and (name in (j.get("after") or []) or j.get("after") == name)
    ]
    if dependents:
        raise UsageError(
            f"job {name!r} is listed in 'after' of {', '.join(map(str, dependents))}; "
            "remove or edit those first"
        )
    del jobs[idx]

"""Typed config model and validation.

`parse_config` turns the loaded YAML (plain dicts or ruamel's round-trip types)
into frozen dataclasses. It collects every problem it finds and raises one
`ConfigError`, so a hand-edited file can be fixed in one pass.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from firstlight.dag import find_cycle
from firstlight.errors import ConfigError
from firstlight.secrets import SecretRef, parse_secret_ref

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}([:-])[0-9A-Fa-f]{2}(\1[0-9A-Fa-f]{2}){4}$")

EVENT_KINDS = frozenset({"new_boot", "manual_pending", "job_failed", "ready"})

# Allowed keys per notifier type (besides `type`, `name` and `events`), and which are required.
NOTIFIER_SCHEMAS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "ntfy": (frozenset({"url", "topic", "token", "priority", "tags"}), frozenset({"topic"})),
    "webhook": (frozenset({"url", "method", "headers"}), frozenset({"url"})),
}
NOT_YET_IMPLEMENTED_NOTIFIERS = frozenset({"mqtt"})


class JobMode(StrEnum):
    AUTO = "auto"
    MANUAL = "manual"


@dataclass(frozen=True)
class Settings:
    poll_interval: float = 60.0
    connect_timeout: float = 10.0
    check_timeout: float = 30.0
    job_timeout: float = 300.0
    history_days: int = 90
    remind_after: float | None = None  # seconds between manual_pending reminders
    max_backoff: float = 3600.0


@dataclass(frozen=True)
class Job:
    name: str
    check: str
    run: str
    after: tuple[str, ...] = ()
    mode: JobMode = JobMode.AUTO
    secret: SecretRef | None = None
    timeout: float | None = None
    description: str | None = None

    @property
    def manual(self) -> bool:
        return self.mode is JobMode.MANUAL


@dataclass(frozen=True)
class Machine:
    name: str
    host: str  # "localhost" for local machines
    user: str  # "" for local machines: jobs run as the user running fl
    local: bool = False  # run jobs on this host directly, without SSH
    port: int | None = None
    identity: str | None = None
    mac: str | None = None
    enabled: bool = True
    poll_interval: float | None = None
    shell: str = "sh"
    wake_via: str | None = None
    wake_broadcast: str | None = None
    description: str | None = None
    jobs: tuple[Job, ...] = ()

    def job(self, name: str) -> Job:
        for j in self.jobs:
            if j.name == name:
                return j
        raise KeyError(name)

    @property
    def deps(self) -> dict[str, tuple[str, ...]]:
        return {j.name: j.after for j in self.jobs}


@dataclass(frozen=True)
class NotifierCfg:
    type: str
    name: str
    options: Mapping[str, Any] = field(default_factory=dict)
    events: frozenset[str] = EVENT_KINDS


@dataclass(frozen=True)
class Config:
    settings: Settings = field(default_factory=Settings)
    notifiers: tuple[NotifierCfg, ...] = ()
    machines: Mapping[str, Machine] = field(default_factory=dict)

    def machine(self, name: str) -> Machine:
        try:
            return self.machines[name]
        except KeyError:
            raise KeyError(name) from None


# --------------------------------------------------------------------------- parsing helpers


class _Problems(list[str]):
    def add(self, path: str, msg: str) -> None:
        self.append(f"{path}: {msg}")


def _is_num(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


def _keys(m: Mapping[str, Any], allowed: set[str] | frozenset[str], path: str, p: _Problems):
    for k in m:
        if k not in allowed:
            p.add(path, f"unknown key {k!r} (allowed: {', '.join(sorted(allowed))})")


def _str(m: Mapping, key: str, path: str, p: _Problems, *, required: bool = False) -> str | None:
    v = m.get(key)
    if v is None:
        if required:
            p.add(path, f"missing required key {key!r}")
        return None
    if not isinstance(v, str) or not v.strip():
        p.add(f"{path}.{key}", "must be a non-empty string")
        return None
    return str(v)


def _positive(m: Mapping, key: str, path: str, p: _Problems) -> float | None:
    v = m.get(key)
    if v is None:
        return None
    if not _is_num(v) or v <= 0:
        p.add(f"{path}.{key}", "must be a positive number (seconds)")
        return None
    return float(v)


def _name(v: Any, path: str, p: _Problems) -> str | None:
    if not isinstance(v, str) or not NAME_RE.match(v):
        p.add(path, f"invalid name {v!r} (letters, digits, '.', '_', '-'; max 63 chars)")
        return None
    return str(v)


# --------------------------------------------------------------------------- sections

_SETTINGS_KEYS = {f for f in Settings.__dataclass_fields__}
_MACHINE_KEYS = {f for f in Machine.__dataclass_fields__ if f != "name"}
_JOB_KEYS = set(Job.__dataclass_fields__)


def _parse_settings(raw: Any, p: _Problems) -> Settings:
    if raw is None:
        return Settings()
    if not isinstance(raw, Mapping):
        p.add("settings", "must be a mapping")
        return Settings()
    _keys(raw, _SETTINGS_KEYS, "settings", p)
    values: dict[str, Any] = {}
    for key in ("poll_interval", "connect_timeout", "check_timeout", "job_timeout"):
        if (v := _positive(raw, key, "settings", p)) is not None:
            values[key] = v
    if (v := _positive(raw, "remind_after", "settings", p)) is not None:
        values["remind_after"] = v
    if (v := _positive(raw, "max_backoff", "settings", p)) is not None:
        values["max_backoff"] = v
    if (v := raw.get("history_days")) is not None:
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            values["history_days"] = int(v)
        else:
            p.add("settings.history_days", "must be a positive integer")
    return Settings(**values)


def _parse_notifiers(raw: Any, p: _Problems) -> tuple[NotifierCfg, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, Sequence) or isinstance(raw, str):
        p.add("notifiers", "must be a list")
        return ()
    out: list[NotifierCfg] = []
    names: set[str] = set()
    for i, item in enumerate(raw):
        path = f"notifiers[{i}]"
        if not isinstance(item, Mapping):
            p.add(path, "must be a mapping")
            continue
        ntype = item.get("type")
        if ntype in NOT_YET_IMPLEMENTED_NOTIFIERS:
            p.add(path, f"notifier type {ntype!r} is not implemented yet")
            continue
        if ntype not in NOTIFIER_SCHEMAS:
            p.add(f"{path}.type", f"must be one of {', '.join(sorted(NOTIFIER_SCHEMAS))}")
            continue
        allowed, required = NOTIFIER_SCHEMAS[ntype]
        _keys(item, allowed | {"type", "name", "events"}, path, p)
        for key in sorted(required):
            if item.get(key) in (None, ""):
                p.add(path, f"missing required key {key!r}")
        name = item.get("name", f"{ntype}-{i}")
        if not isinstance(name, str) or not name:
            p.add(f"{path}.name", "must be a non-empty string")
            continue
        if name in names:
            p.add(f"{path}.name", f"duplicate notifier name {name!r}")
        names.add(name)
        events = EVENT_KINDS
        if (ev := item.get("events")) is not None:
            if not isinstance(ev, Sequence) or isinstance(ev, str):
                p.add(f"{path}.events", "must be a list")
            else:
                bad = [e for e in ev if e not in EVENT_KINDS]
                if bad:
                    p.add(f"{path}.events", f"unknown events {bad}; known: {sorted(EVENT_KINDS)}")
                events = frozenset(e for e in ev if e in EVENT_KINDS)
        headers = item.get("headers") if ntype == "webhook" else None
        if headers is not None and not (
            isinstance(headers, Mapping)
            and all(isinstance(k, str) and isinstance(v, str) for k, v in headers.items())
        ):
            p.add(f"{path}.headers", "must be a mapping of strings")
        for key in ("token",):
            if isinstance(item.get(key), str) and item[key].startswith("prompt"):
                p.add(f"{path}.{key}", "notifiers run unattended; use a cmd: or env: reference")
        options = {k: _plain(v) for k, v in item.items() if k not in ("type", "name", "events")}
        out.append(NotifierCfg(type=ntype, name=name, options=options, events=events))
    return tuple(out)


def _plain(v: Any) -> Any:
    """Strip ruamel round-trip types so the model holds plain Python values."""
    if isinstance(v, Mapping):
        return {str(k): _plain(x) for k, x in v.items()}
    if isinstance(v, Sequence) and not isinstance(v, str):
        return [_plain(x) for x in v]
    if isinstance(v, bool):
        return bool(v)
    if isinstance(v, int):
        return int(v)
    if isinstance(v, float):
        return float(v)
    if isinstance(v, str):
        return str(v)
    return v


def _parse_job(raw: Any, path: str, p: _Problems) -> Job | None:
    if not isinstance(raw, Mapping):
        p.add(path, "must be a mapping")
        return None
    _keys(raw, _JOB_KEYS, path, p)
    before = len(p)
    name = _name(raw.get("name"), f"{path}.name", p)
    check = _str(raw, "check", path, p, required=True)
    run = _str(raw, "run", path, p, required=True)
    after_raw = raw.get("after", ())
    if isinstance(after_raw, str):
        after_raw = [after_raw]
    after: tuple[str, ...] = ()
    if not isinstance(after_raw, Sequence) or not all(isinstance(a, str) for a in after_raw):
        p.add(f"{path}.after", "must be a list of job names")
    else:
        after = tuple(str(a) for a in after_raw)
        if len(set(after)) != len(after):
            p.add(f"{path}.after", "lists a job more than once")
    mode = JobMode.AUTO
    if (m := raw.get("mode")) is not None:
        try:
            mode = JobMode(m)
        except ValueError:
            p.add(f"{path}.mode", "must be 'auto' or 'manual'")
    secret = None
    if (s := raw.get("secret")) is not None:
        if not isinstance(s, str):
            p.add(f"{path}.secret", "must be a string reference")
        else:
            try:
                secret = parse_secret_ref(s)
            except ValueError as e:
                p.add(f"{path}.secret", str(e))
    if secret is not None and secret.interactive and mode is JobMode.AUTO:
        p.add(
            f"{path}.secret",
            "'prompt' secrets need a human; set mode: manual or use a cmd:/env: reference",
        )
    timeout = _positive(raw, "timeout", path, p)
    description = _str(raw, "description", path, p)
    if len(p) != before or name is None or check is None or run is None:
        return None
    return Job(
        name=name,
        check=check,
        run=run,
        after=after,
        mode=mode,
        secret=secret,
        timeout=timeout,
        description=description,
    )


def _parse_machine(name: str, raw: Any, p: _Problems) -> Machine | None:
    path = f"machines.{name}"
    if not isinstance(raw, Mapping):
        p.add(path, "must be a mapping")
        return None
    _keys(raw, _MACHINE_KEYS, path, p)
    before = len(p)
    local = raw.get("local", False)
    if not isinstance(local, bool):
        p.add(f"{path}.local", "must be true or false")
        local = False
    if local:
        # Local jobs run as the user running fl; SSH-only settings make no sense here.
        for key in ("host", "user", "port", "identity", "mac"):
            if raw.get(key) is not None:
                p.add(f"{path}.{key}", "not used by a local machine (local: true); remove it")
    host = "localhost" if local else _str(raw, "host", path, p, required=True)
    user = "" if local else _str(raw, "user", path, p, required=True)
    port = raw.get("port")
    if port is not None and not (
        isinstance(port, int) and not isinstance(port, bool) and 0 < port < 65536
    ):
        p.add(f"{path}.port", "must be an integer between 1 and 65535")
    identity = _str(raw, "identity", path, p)
    mac = _str(raw, "mac", path, p)
    if mac is not None and not MAC_RE.match(mac):
        p.add(f"{path}.mac", f"invalid MAC address {mac!r}")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        p.add(f"{path}.enabled", "must be true or false")
    poll = _positive(raw, "poll_interval", path, p)
    shell = _str(raw, "shell", path, p) or "sh"
    wake_via = _str(raw, "wake_via", path, p)
    if wake_via == name:
        p.add(f"{path}.wake_via", "a machine cannot wake itself")
    broadcast = _str(raw, "wake_broadcast", path, p)
    if broadcast is not None:
        try:
            ipaddress.IPv4Address(broadcast)
        except ValueError:
            p.add(f"{path}.wake_broadcast", f"invalid IPv4 address {broadcast!r}")
    description = _str(raw, "description", path, p)

    jobs_raw = raw.get("jobs") or []
    jobs: list[Job] = []
    if not isinstance(jobs_raw, Sequence) or isinstance(jobs_raw, str):
        p.add(f"{path}.jobs", "must be a list")
        jobs_raw = []
    seen: dict[str, int] = {}
    for i, jraw in enumerate(jobs_raw):
        jpath = f"{path}.jobs[{i}]"
        job = _parse_job(jraw, jpath, p)
        if job is None:
            continue
        if job.name in seen:
            p.add(f"{jpath}.name", f"duplicate job name {job.name!r} (also jobs[{seen[job.name]}])")
            continue
        seen[job.name] = i
        jobs.append(job)
    names = {j.name for j in jobs}
    declared = {
        jr.get("name")
        for jr in jobs_raw
        if isinstance(jr, Mapping) and isinstance(jr.get("name"), str)
    }
    for job in jobs:
        apath = f"{path}.jobs[{seen[job.name]}].after"
        for dep in job.after:
            if dep == job.name:
                p.add(apath, "a job cannot run after itself")
            elif dep not in declared:
                p.add(apath, f"unknown job {dep!r}")
    cycle = find_cycle({j.name: [d for d in j.after if d in names and d != j.name] for j in jobs})
    if cycle:
        p.add(f"{path}.jobs", "dependency cycle: " + " -> ".join(cycle))

    if len(p) != before or host is None or user is None:
        return None
    return Machine(
        name=name,
        host=host,
        user=user,
        local=local,
        port=int(port) if port is not None else None,
        identity=identity,
        mac=mac,
        enabled=bool(enabled),
        poll_interval=poll,
        shell=shell,
        wake_via=wake_via,
        wake_broadcast=broadcast,
        description=description,
        jobs=tuple(jobs),
    )


def parse_config(raw: Any, source: str | None = None) -> Config:
    """Validate and convert loaded YAML into a `Config`; raises `ConfigError`."""
    p = _Problems()
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise ConfigError(["top level must be a mapping"], source)
    _keys(raw, {"settings", "notifiers", "machines"}, "<top>", p)
    settings = _parse_settings(raw.get("settings"), p)
    notifiers = _parse_notifiers(raw.get("notifiers"), p)
    machines: dict[str, Machine] = {}
    mraw = raw.get("machines") or {}
    if not isinstance(mraw, Mapping):
        p.add("machines", "must be a mapping of name -> machine")
        mraw = {}
    for name, m in mraw.items():
        if _name(name, f"machines.{name}", p) is None:
            continue
        machine = _parse_machine(str(name), m, p)
        if machine is not None:
            machines[machine.name] = machine
    for m in machines.values():
        if m.wake_via is not None and m.wake_via not in mraw:
            p.add(f"machines.{m.name}.wake_via", f"unknown machine {m.wake_via!r}")
    if p:
        raise ConfigError(list(p), source)
    return Config(settings=settings, notifiers=notifiers, machines=machines)

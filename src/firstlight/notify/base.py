"""Notification events, the notifier interfaces, and the fan-out hub."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from firstlight.config import NotifierCfg

if TYPE_CHECKING:
    from firstlight.engine import MachineReport

log = logging.getLogger("firstlight.notify")

NEW_BOOT = "new_boot"
MANUAL_PENDING = "manual_pending"
JOB_FAILED = "job_failed"
READY = "ready"


@dataclass(frozen=True)
class Event:
    kind: str  # one of config.EVENT_KINDS
    machine: str
    title: str
    message: str
    boot_id: str | None = None
    job: str | None = None
    timestamp: float = field(default_factory=time.time)
    details: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@runtime_checkable
class Notifier(Protocol):
    """Delivers events somewhere. Raise on failure; the hub logs and retries next cycle."""

    async def send(self, event: Event) -> None: ...

    async def aclose(self) -> None: ...


@runtime_checkable
class StatePublisher(Protocol):
    """Publishes the full machine state every poll (e.g. MQTT / Home Assistant entities).

    Optional: a notifier implements this too if it wants continuous state, not just events.
    """

    async def publish_state(self, report: MachineReport) -> None: ...


class NotifierHub:
    def __init__(
        self,
        notifiers: list[tuple[NotifierCfg, Notifier]],
        redact: Callable[[str], str] = lambda s: s,
    ) -> None:
        self.notifiers = notifiers
        self._redact = redact

    def interested(self, kind: str) -> list[tuple[NotifierCfg, Notifier]]:
        return [(cfg, n) for cfg, n in self.notifiers if kind in cfg.events]

    async def emit(self, event: Event) -> bool:
        """Send to every notifier subscribed to the event kind.

        Returns True if every interested notifier accepted it (or none is interested),
        so the caller only marks the event as delivered when nothing was lost.
        """
        event = Event(
            kind=event.kind,
            machine=event.machine,
            title=self._redact(event.title),
            message=self._redact(event.message),
            boot_id=event.boot_id,
            job=event.job,
            timestamp=event.timestamp,
            details=event.details,
        )
        ok = True
        for cfg, notifier in self.interested(event.kind):
            try:
                await notifier.send(event)
                log.info("notified %s via %s: %s", event.machine, cfg.name, event.title)
            except Exception as e:  # a broken notifier must never stop the daemon
                ok = False
                log.warning("notifier %s failed: %s", cfg.name, self._redact(str(e)))
        return ok

    async def publish_state(self, report: MachineReport) -> None:
        for cfg, notifier in self.notifiers:
            if isinstance(notifier, StatePublisher):
                try:
                    await notifier.publish_state(report)
                except Exception as e:
                    log.warning("state publisher %s failed: %s", cfg.name, self._redact(str(e)))

    async def aclose(self) -> None:
        for _, notifier in self.notifiers:
            try:
                await notifier.aclose()
            except Exception as e:
                log.debug("closing notifier failed: %s", e)

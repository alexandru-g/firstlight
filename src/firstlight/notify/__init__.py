"""Pluggable notifiers. Add a type by implementing `Notifier` and registering it here
(and its allowed keys in `config.model.NOTIFIER_SCHEMAS`)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

import httpx

from firstlight.config import Config
from firstlight.notify.base import (
    JOB_FAILED,
    MANUAL_PENDING,
    NEW_BOOT,
    READY,
    Event,
    Notifier,
    NotifierHub,
    StatePublisher,
)
from firstlight.notify.http import NtfyNotifier, WebhookNotifier
from firstlight.secrets import SecretResolver

Factory = Callable[[str, Mapping[str, Any], httpx.AsyncClient, SecretResolver], Notifier]

REGISTRY: dict[str, Factory] = {
    "ntfy": NtfyNotifier,
    "webhook": WebhookNotifier,
    # "mqtt": HomeAssistantPublisher  -- see notify/mqtt.py (not implemented yet)
}


def build_hub(config: Config, client: httpx.AsyncClient, resolver: SecretResolver) -> NotifierHub:
    notifiers = [
        (cfg, REGISTRY[cfg.type](cfg.name, cfg.options, client, resolver))
        for cfg in config.notifiers
    ]
    return NotifierHub(notifiers, redact=resolver.redactor)


__all__ = [
    "JOB_FAILED",
    "MANUAL_PENDING",
    "NEW_BOOT",
    "READY",
    "REGISTRY",
    "Event",
    "Notifier",
    "NotifierHub",
    "StatePublisher",
    "build_hub",
]

"""HTTP notifiers: ntfy and a generic JSON webhook."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx

from firstlight.notify.base import JOB_FAILED, MANUAL_PENDING, NEW_BOOT, READY, Event
from firstlight.secrets import SecretResolver, parse_secret_ref

DEFAULT_NTFY_URL = "https://ntfy.sh"

_NTFY_PRIORITY = {JOB_FAILED: 4, MANUAL_PENDING: 4, NEW_BOOT: 3, READY: 3}
_NTFY_TAGS = {
    JOB_FAILED: ["x"],
    MANUAL_PENDING: ["key"],
    NEW_BOOT: ["arrows_counterclockwise"],
    READY: ["white_check_mark"],
}


def _is_ref(value: str) -> bool:
    return value.startswith(("cmd:", "env:"))


async def resolve_value(value: str, resolver: SecretResolver, label: str) -> str:
    """Config values for credentials may be literal or a cmd:/env: secret reference."""
    if _is_ref(value):
        return (await resolver.resolve(parse_secret_ref(value), label)).reveal()
    return value


class NtfyNotifier:
    """Publishes JSON to the ntfy root URL (https://docs.ntfy.sh/publish/#publish-as-json)."""

    def __init__(
        self,
        name: str,
        options: Mapping[str, Any],
        client: httpx.AsyncClient,
        resolver: SecretResolver,
    ) -> None:
        self.name = name
        self.url = str(options.get("url") or DEFAULT_NTFY_URL).rstrip("/") + "/"
        self.topic = str(options["topic"])
        self.token_ref: str | None = options.get("token")
        self.priority = options.get("priority")
        self.tags = list(options.get("tags") or [])
        self.client = client
        self.resolver = resolver
        self._token: str | None = None

    async def _headers(self) -> dict[str, str]:
        if not self.token_ref:
            return {}
        if self._token is None:
            self._token = await resolve_value(self.token_ref, self.resolver, f"{self.name} token")
        return {"Authorization": f"Bearer {self._token}"}

    def payload(self, event: Event) -> dict[str, Any]:
        return {
            "topic": self.topic,
            "title": event.title,
            "message": event.message,
            "priority": int(self.priority or _NTFY_PRIORITY.get(event.kind, 3)),
            "tags": [*_NTFY_TAGS.get(event.kind, []), *self.tags],
        }

    async def send(self, event: Event) -> None:
        resp = await self.client.post(
            self.url, json=self.payload(event), headers=await self._headers()
        )
        resp.raise_for_status()

    async def aclose(self) -> None:
        pass


class WebhookNotifier:
    """POSTs (or PUTs) the event as JSON to an arbitrary URL."""

    def __init__(
        self,
        name: str,
        options: Mapping[str, Any],
        client: httpx.AsyncClient,
        resolver: SecretResolver,
    ) -> None:
        self.name = name
        self.url = str(options["url"])
        self.method = str(options.get("method") or "POST").upper()
        self.header_refs: dict[str, str] = dict(options.get("headers") or {})
        self.client = client
        self.resolver = resolver
        self._headers: dict[str, str] | None = None

    async def headers(self) -> dict[str, str]:
        if self._headers is None:
            self._headers = {
                k: await resolve_value(v, self.resolver, f"{self.name} header {k}")
                for k, v in self.header_refs.items()
            }
        return self._headers

    async def send(self, event: Event) -> None:
        body = {"source": "firstlight", "event": event.kind, **event.as_dict()}
        resp = await self.client.request(
            self.method, self.url, json=body, headers=await self.headers()
        )
        resp.raise_for_status()

    async def aclose(self) -> None:
        pass

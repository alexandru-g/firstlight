"""MQTT / Home Assistant publisher: interface stub, not implemented yet.

Planned design, so the rest of firstlight doesn't need to change when this lands:

* Implements both `Notifier` (events: new boot, manual pending, job failed, ready)
  and `StatePublisher` (`publish_state` is called by the daemon after every poll).
* On connect, publish retained Home Assistant discovery configs under
  ``homeassistant/<component>/firstlight_<machine>/.../config``:
  - a ``sensor`` for the machine state (offline/pending/partial/ready)
  - a ``binary_sensor`` per job (problem = check failing)
  - a ``sensor`` for boot_id / uptime
* State topics: ``firstlight/<machine>/state`` (JSON of `render.report_dict`), with an
  availability topic driven by an MQTT last-will so HA shows the daemon going away.
* Events go to ``firstlight/<machine>/event`` (non-retained) for HA automations.
* Credentials use the same ``cmd:`` / ``env:`` references as the other notifiers.

Config (validation currently rejects ``type: mqtt`` with "not implemented yet"):

    notifiers:
      - type: mqtt
        url: mqtts://broker.lan:8883
        username: firstlight
        password: "cmd:op read op://homelab/mqtt/password"
        discovery_prefix: homeassistant
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from firstlight.notify.base import Event

if TYPE_CHECKING:
    from firstlight.engine import MachineReport


class HomeAssistantPublisher:
    def __init__(self, name: str, options: Mapping[str, Any]) -> None:
        raise NotImplementedError("the MQTT / Home Assistant publisher is not implemented yet")

    async def send(self, event: Event) -> None:
        raise NotImplementedError

    async def publish_state(self, report: MachineReport) -> None:
        raise NotImplementedError

    async def aclose(self) -> None:
        raise NotImplementedError

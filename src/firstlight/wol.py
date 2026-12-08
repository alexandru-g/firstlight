"""Wake-on-LAN: build magic packets, send them locally or from a relay over SSH, wait for SSH.

A magic packet is a UDP broadcast, so it doesn't cross routers or Tailscale. When the
controller is not on the target's LAN, set `wake_via: <machine>` to send it from an
always-on host there. That host needs `python3`, `wakeonlan` or `etherwake`.
"""

from __future__ import annotations

import asyncio
import logging
import shlex
import socket
import time

from firstlight.config import Machine, Settings
from firstlight.config.model import MAC_RE
from firstlight.engine import Probe, probe

__all__ = ["Probe"]
from firstlight.errors import ExitCode, FirstlightError
from firstlight.ssh import Connector, SSHError

log = logging.getLogger("firstlight.wol")

DEFAULT_BROADCAST = "255.255.255.255"
WOL_PORT = 9
REPEAT = 3  # UDP is lossy; send a few
POLL_SECONDS = 5.0


class WakeError(FirstlightError):
    exit_code = ExitCode.OFFLINE


def mac_bytes(mac: str) -> bytes:
    if not MAC_RE.match(mac):
        raise ValueError(f"invalid MAC address {mac!r}")
    return bytes.fromhex(mac.replace(":", "").replace("-", ""))


def magic_packet(mac: str) -> bytes:
    return b"\xff" * 6 + mac_bytes(mac) * 16


def send_local(mac: str, broadcast: str = DEFAULT_BROADCAST, port: int = WOL_PORT) -> None:
    packet = magic_packet(mac)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for _ in range(REPEAT):
            s.sendto(packet, (broadcast, port))


_RELAY_SCRIPT = """\
if command -v python3 >/dev/null 2>&1; then
  exec python3 -c 'import socket, sys
mac = bytes.fromhex(sys.argv[1].replace(":", "").replace("-", ""))
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
for _ in range(3):
    s.sendto(b"\\xff" * 6 + mac * 16, (sys.argv[2], int(sys.argv[3])))' "$mac" "$bcast" "$port"
fi
if command -v wakeonlan >/dev/null 2>&1; then exec wakeonlan -i "$bcast" -p "$port" "$mac"; fi
if command -v etherwake >/dev/null 2>&1; then exec etherwake "$mac"; fi
if command -v ether-wake >/dev/null 2>&1; then exec ether-wake "$mac"; fi
echo "relay has none of: python3, wakeonlan, etherwake" >&2
exit 127
"""


def relay_command(mac: str, broadcast: str = DEFAULT_BROADCAST, port: int = WOL_PORT) -> str:
    """Shell script run on the relay. Values are validated and quoted, never interpolated raw."""
    mac_bytes(mac)  # validates
    socket.inet_aton(broadcast)  # validates
    head = f"mac={shlex.quote(mac)}; bcast={shlex.quote(broadcast)}; port={int(port)}\n"
    return head + _RELAY_SCRIPT


async def send_via(
    relay: Machine, mac: str, broadcast: str, connector: Connector, settings: Settings
) -> None:
    try:
        ex = await connector.connect(relay, settings)
    except SSHError as e:
        raise WakeError(f"wake relay {relay.name} unreachable: {e}") from None
    try:
        res = await ex.exec(relay_command(mac, broadcast), timeout=settings.check_timeout)
    finally:
        await ex.close()
    if not res.ok:
        raise WakeError(
            f"wake relay {relay.name} could not send the packet ({res.describe()}): "
            f"{res.stderr.strip()[:200]}"
        )


async def try_probe(machine: Machine, connector: Connector, settings: Settings) -> Probe | None:
    try:
        ex = await connector.connect(machine, settings)
    except SSHError:
        return None
    try:
        return await probe(ex, settings)
    except SSHError:
        return None
    finally:
        await ex.close()


async def wait_for_ssh(
    machine: Machine,
    connector: Connector,
    settings: Settings,
    timeout: float,
    interval: float = POLL_SECONDS,
) -> Probe | None:
    """Poll until SSH answers and boot_id is readable, or `timeout` elapses."""
    deadline = time.monotonic() + timeout
    while True:
        if (p := await try_probe(machine, connector, settings)) is not None:
            return p
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        await asyncio.sleep(min(interval, remaining))

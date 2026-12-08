from __future__ import annotations

import json
import shutil
import socket
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from firstlight import wol
from firstlight.cli.app import app
from firstlight.cli.context import STATE
from firstlight.config import Settings, parse_config
from tests.fakes import FakeConnector, FakeHost

MAC = "aa:bb:cc:dd:ee:0f"


def _listener() -> tuple[socket.socket, int]:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    s.settimeout(5)
    return s, s.getsockname()[1]


def test_magic_packet():
    p = wol.magic_packet(MAC)
    assert len(p) == 102
    assert p[:6] == b"\xff" * 6
    assert p[6:] == bytes.fromhex("aabbccddee0f") * 16
    assert wol.magic_packet("AA-BB-CC-DD-EE-0F") == p
    with pytest.raises(ValueError):
        wol.magic_packet("aa:bb:cc:dd:ee")


def test_send_local_delivers_packet():
    s, port = _listener()
    with s:
        wol.send_local(MAC, "127.0.0.1", port)
        data, _ = s.recvfrom(1024)
    assert data == wol.magic_packet(MAC)


def test_relay_command_rejects_bad_input():
    with pytest.raises(ValueError):
        wol.relay_command("aa:bb:cc:dd:ee:ff; rm -rf /")
    with pytest.raises(OSError):
        wol.relay_command(MAC, "not-an-ip; reboot")


@pytest.mark.skipif(shutil.which("python3") is None, reason="needs python3")
def test_relay_script_sends_packet_from_sh():
    s, port = _listener()
    with s:
        proc = subprocess.run(
            ["sh", "-c", wol.relay_command(MAC, "127.0.0.1", port)],
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert proc.returncode == 0, proc.stderr
        data, _ = s.recvfrom(1024)
    assert data == wol.magic_packet(MAC)


def _machines():
    raw = {
        "machines": {
            "pc": {"host": "pc", "user": "u", "mac": MAC, "wake_via": "nas"},
            "nas": {"host": "nas", "user": "u"},
        }
    }
    return parse_config(raw)


async def test_send_via_runs_script_on_relay():
    cfg = _machines()
    nas = FakeHost()
    await wol.send_via(
        cfg.machine("nas"), MAC, "192.168.1.255", FakeConnector({"nas": nas}), Settings()
    )
    (cmd,) = nas.run_commands()
    assert cmd.startswith(f"mac={MAC}; bcast=192.168.1.255; port=9\n")


async def test_send_via_unreachable_relay():
    cfg = _machines()
    with pytest.raises(wol.WakeError, match="relay nas unreachable"):
        await wol.send_via(
            cfg.machine("nas"), MAC, "1.2.3.4",
            FakeConnector({"nas": FakeHost(reachable=False)}), Settings(),
        )  # fmt: skip


async def test_wait_for_ssh():
    cfg = _machines()
    pc = FakeHost(reachable=False)

    class ComesUp(FakeConnector):
        """Unreachable for the first two attempts, then up."""

        attempts = 0

        async def connect(self, machine, settings):
            self.attempts += 1
            pc.reachable = self.attempts >= 3
            return await super().connect(machine, settings)

    connector = ComesUp({"pc": pc})
    probe = await wol.wait_for_ssh(
        cfg.machine("pc"), connector, Settings(), timeout=5, interval=0.01
    )
    assert probe is not None and probe.boot_id == pc.boot_id
    assert connector.attempts == 3

    never = FakeHost(reachable=False)
    gone = FakeConnector({"pc": never})
    probe = await wol.wait_for_ssh(cfg.machine("pc"), gone, Settings(), timeout=0.05, interval=0.01)
    assert probe is None


# --------------------------------------------------------------------------- CLI

CONFIG = f"""\
machines:
  pc:
    host: pc.ts.net
    user: root
    mac: "{MAC}"
    wake_broadcast: 192.168.1.255
    jobs:
      - name: svc
        check: test svc
        run: set svc
  nomac:
    host: x
    user: root
"""


@pytest.fixture
def pc(config_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[FakeHost, list]:
    config_path.write_text(CONFIG)
    host = FakeHost(reachable=False)
    sent: list[tuple[str, str]] = []

    def fake_send(mac, broadcast, port=9):
        sent.append((mac, broadcast))
        host.reachable = True

    monkeypatch.setattr(wol, "send_local", fake_send)
    monkeypatch.setattr(wol, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(STATE, "connector_factory", lambda: FakeConnector({"pc": host}))
    return host, sent


def fl(*args):
    return CliRunner().invoke(app, list(args))


def test_cli_wake_then_runs_jobs(pc):
    host, sent = pc
    r = fl("wake", "pc")
    assert r.exit_code == 0, r.output
    assert sent == [(MAC, "192.168.1.255")]
    assert host.flags == {"svc"}
    r = fl("logs", "pc", "--json")
    assert json.loads(r.stdout)["runs"][0]["trigger"] == "wake"


def test_cli_wake_already_up_sends_nothing(pc):
    host, sent = pc
    host.reachable = True
    r = fl("wake", "pc", "--no-run")
    assert r.exit_code == 0
    assert "already up" in r.stdout
    assert sent == []
    assert host.run_commands() == []


def test_cli_wake_times_out(pc, monkeypatch: pytest.MonkeyPatch):
    host, sent = pc
    monkeypatch.setattr(wol, "send_local", lambda *a, **k: sent.append(a))
    r = fl("wake", "pc", "--timeout", "1")
    assert r.exit_code == 5
    assert "did not come up" in r.stdout


def test_cli_wake_needs_mac(pc):
    r = fl("wake", "nomac")
    assert r.exit_code == 2
    assert "no 'mac'" in r.stderr

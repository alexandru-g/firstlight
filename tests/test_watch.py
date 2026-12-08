from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from firstlight.cli.app import app
from firstlight.cli.context import STATE
from firstlight.cli.watch import unit_text
from firstlight.config import ConfigStore
from firstlight.engine import JobStatus, MachineState
from firstlight.lock import machine_lock
from firstlight.notify import Event, NotifierHub
from firstlight.notify.http import NtfyNotifier, WebhookNotifier
from firstlight.secrets import SecretResolver
from firstlight.state import StateDB
from firstlight.watch import Watcher
from tests.fakes import FakeConnector, FakeHost

BOOT_A = "aaaaaaaa-1111-1111-1111-111111111111"
BOOT_B = "bbbbbbbb-2222-2222-2222-222222222222"

CONFIG = """\
settings:
  poll_interval: 60
  remind_after: 3600
notifiers:
  - type: ntfy
    url: https://ntfy.example
    topic: lab-events
    token: env:FL_NTFY_TOKEN
  - type: webhook
    name: hook
    url: https://hooks.example/fl
    events: [job_failed]
    headers:
      X-Token: env:FL_HOOK_TOKEN
machines:
  lab:
    host: lab.ts.net
    user: root
    jobs:
      - name: unlock
        check: test unlock
        run: set unlock
        secret: env:FL_UNLOCK_KEY
        mode: manual
      - name: mount
        after: [unlock]
        check: test mount
        run: set mount
      - name: containers
        after: [mount]
        check: test containers
        run: set containers
      - name: net
        check: test net
        run: set net
"""


class Clock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class Sink:
    """Captures HTTP requests made by notifiers; can be told to fail."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.status = 200

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status)

    def events(self) -> list[tuple[str, str]]:
        """(notifier, kind/title) pairs, in order."""
        out = []
        for r in self.requests:
            body = json.loads(r.content)
            if r.url.host == "ntfy.example":
                out.append(("ntfy", body["title"]))
            else:
                out.append(("hook", body["event"]))
        return out

    def clear(self) -> None:
        self.requests.clear()


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FL_NTFY_TOKEN", "tk_ntfy_secret")
    monkeypatch.setenv("FL_HOOK_TOKEN", "hook-secret")
    monkeypatch.setenv("FL_UNLOCK_KEY", "unlock-secret")


@pytest.fixture
def setup(tmp_path: Path, config_path: Path, env):
    config_path.write_text(CONFIG)
    host = FakeHost(boot_id=BOOT_A, uptime=45)
    sink = Sink()
    clock = Clock()
    db = StateDB(tmp_path / "state.db")
    client = httpx.AsyncClient(transport=httpx.MockTransport(sink.handler))
    watcher = Watcher(
        config_path,
        ConfigStore(config_path).load,
        FakeConnector({"lab": host}),
        db,
        http=client,
        clock=clock,
    )
    yield watcher, host, sink, clock, db
    db.close()


def lab(watcher: Watcher):
    return watcher.config.machine("lab")


def statuses(report) -> dict[str, JobStatus]:
    return {j.job: j.status for j in report.jobs}


# --------------------------------------------------------------------------- daemon cycles


async def test_boot_lifecycle(setup):
    watcher, host, sink, clock, db = setup

    # 1. fresh boot: auto jobs run, manual job waits for a human
    report = await watcher.cycle(lab(watcher))
    assert statuses(report) == {
        "unlock": JobStatus.PENDING,
        "mount": JobStatus.SKIPPED,
        "containers": JobStatus.SKIPPED,
        "net": JobStatus.RAN,
    }
    assert sink.events() == [("ntfy", "lab booted"), ("ntfy", "lab: unlock needs you")]
    assert host.run_commands() == ["set net"]  # never the manual job
    assert [r.trigger for r in db.runs("lab")] == ["watch"]

    # 2. nothing new: no duplicate notifications, no new run row
    sink.clear()
    clock.t += 60
    await watcher.cycle(lab(watcher))
    assert sink.events() == []
    assert len(db.runs("lab")) == 1

    # 3. the human unlocks (fl run); the daemon finishes the chain and says so
    host.flags.add("unlock")
    clock.t += 60
    report = await watcher.cycle(lab(watcher))
    assert report.state is MachineState.READY
    assert statuses(report)["mount"] is JobStatus.RAN
    assert sink.events() == [("ntfy", "lab is ready")]
    assert db.boots("lab")[0]["ready_at"] == clock.t

    # 4. reboot: announced again, with the previous boot id
    sink.clear()
    host.reboot(BOOT_B)
    clock.t += 600
    await watcher.cycle(lab(watcher))
    assert sink.events() == [("ntfy", "lab booted"), ("ntfy", "lab: unlock needs you")]
    body = json.loads(sink.requests[0].content)
    assert BOOT_A[:8] in body["message"] and BOOT_B[:8] in body["message"]


async def test_first_sight_of_long_running_ready_machine_is_quiet(setup):
    watcher, host, sink, clock, _ = setup
    host.uptime = 10 * 86400
    host.flags |= {"unlock", "mount", "containers", "net"}
    report = await watcher.cycle(lab(watcher))
    assert report.state is MachineState.READY
    assert sink.events() == []


async def test_manual_reminder(setup):
    watcher, host, sink, clock, _ = setup
    host.flags.add("net")
    await watcher.cycle(lab(watcher))
    sink.clear()
    clock.t += 1800
    await watcher.cycle(lab(watcher))
    assert sink.events() == []
    clock.t += 1801  # past remind_after
    await watcher.cycle(lab(watcher))
    assert sink.events() == [("ntfy", "lab: unlock needs you")]


async def test_failure_backoff_and_single_notification(setup, config_path: Path):
    watcher, host, sink, clock, _ = setup
    config_path.write_text(CONFIG.replace("run: set net", "run: fail"))
    await watcher.maybe_reload()
    host.flags.add("unlock")  # so only `net` fails

    report = await watcher.cycle(lab(watcher))
    assert statuses(report)["net"] is JobStatus.FAILED
    failed = [e for e in sink.events() if "failed" in e[1]]
    assert failed == [("ntfy", "lab: net failed"), ("hook", "job_failed")]
    assert host.run_commands().count("fail") == 1

    # within the backoff window (2 x poll), the job is not retried
    sink.clear()
    clock.t += 60
    report = await watcher.cycle(lab(watcher))
    assert statuses(report)["net"] is JobStatus.SKIPPED
    assert "backing off" in report.jobs[-1].reason
    assert host.run_commands().count("fail") == 1

    # after it, retried; still failing, but not notified again this boot
    clock.t += 70
    await watcher.cycle(lab(watcher))
    assert host.run_commands().count("fail") == 2
    assert [e for e in sink.events() if "failed" in e[1]] == []
    # second failure doubles the wait: 60 * 2**2 = 240 s
    clock.t += 200
    await watcher.cycle(lab(watcher))
    assert host.run_commands().count("fail") == 2

    # a reboot resets the backoff and the notification
    host.reboot(BOOT_B)
    host.flags.add("unlock")
    await watcher.cycle(lab(watcher))
    assert host.run_commands().count("fail") == 3
    assert ("hook", "job_failed") in sink.events()


async def test_failed_delivery_is_retried_next_poll(setup):
    watcher, host, sink, clock, db = setup
    host.flags |= {"unlock", "mount", "containers", "net"}
    sink.status = 503
    await watcher.cycle(lab(watcher))
    assert db.last_notified("lab", BOOT_A, "new_boot") is None
    sink.status = 200
    sink.clear()
    clock.t += 60
    await watcher.cycle(lab(watcher))
    assert ("ntfy", "lab booted") in sink.events()
    assert db.last_notified("lab", BOOT_A, "new_boot") is not None


async def test_secrets_redacted_from_notifications(setup, config_path: Path):
    watcher, host, sink, clock, _ = setup
    leaky = CONFIG.replace(
        "check: test net\n        run: set net",
        "check: test net\n        run: echo-stdin\n        secret: env:FL_UNLOCK_KEY",
    )
    config_path.write_text(leaky)
    await watcher.maybe_reload()
    await watcher.cycle(lab(watcher))
    blob = b"".join(r.content for r in sink.requests)
    assert b"unlock-secret" not in blob
    assert b"***" in blob


async def test_busy_machine_is_skipped(setup):
    watcher, host, sink, clock, _ = setup
    with machine_lock("lab"):
        assert await watcher.cycle(lab(watcher)) is None
    assert host.connects == 0


async def test_offline_machine(setup):
    watcher, host, sink, clock, db = setup
    host.reachable = False
    report = await watcher.cycle(lab(watcher))
    assert report.state is MachineState.OFFLINE
    assert sink.events() == []
    assert db.machine_state("lab")["state"] == "offline"


async def test_config_reload(setup, config_path: Path):
    watcher, host, sink, clock, _ = setup
    assert not await watcher.maybe_reload()
    config_path.write_text(CONFIG.replace("poll_interval: 60", "poll_interval: 5"))
    assert await watcher.maybe_reload()
    assert watcher.config.settings.poll_interval == 5
    config_path.write_text("machines: [broken")
    assert not await watcher.maybe_reload()
    assert watcher.config.settings.poll_interval == 5  # kept the last good config


async def test_serve_polls_and_stops(setup, config_path: Path):
    watcher, host, sink, clock, _ = setup
    config_path.write_text(CONFIG.replace("poll_interval: 60", "poll_interval: 0.05"))
    await watcher.maybe_reload()
    stop = asyncio.Event()
    task = asyncio.create_task(watcher.serve(stop))
    for _ in range(100):
        await asyncio.sleep(0.02)
        if host.connects >= 2:
            break
    assert json.loads(watcher.status_path.read_text())["machines"][0]["machine"] == "lab"
    stop.set()
    await asyncio.wait_for(task, 5)
    assert host.connects >= 2
    assert not watcher.status_path.exists()  # gone with the daemon: readers fall back


# --------------------------------------------------------------------------- status.json


def snapshot(watcher: Watcher) -> dict:
    doc = json.loads(watcher.status_path.read_text())
    assert doc["version"] == 1 and isinstance(doc["updated_at"], float)
    (machine,) = doc["machines"]
    return machine


async def test_status_file_after_each_poll(setup, tmp_path: Path):
    watcher, host, sink, clock, _ = setup
    assert watcher.status_path == tmp_path / "state" / "status.json"
    assert not watcher.status_path.exists()

    await watcher.cycle(lab(watcher))
    m = snapshot(watcher)
    assert (m["machine"], m["state"], m["reachable"]) == ("lab", "partial", True)
    assert m["polled_at"] == clock.t and m["poll_interval"] == 60
    assert m["waiting"] == ["unlock"] and m["failing"] == []
    jobs = {j["name"]: j for j in m["jobs"]}
    assert jobs["unlock"]["status"] == "pending" and jobs["unlock"]["waiting"]
    assert jobs["unlock"]["manual"] and not jobs["unlock"]["satisfied"]
    assert jobs["mount"]["status"] == "skipped" and not jobs["mount"]["waiting"]
    assert jobs["net"]["status"] == "ran" and jobs["net"]["satisfied"]
    assert "check" not in jobs["net"] and "run" not in jobs["net"]  # no command output
    assert watcher.status_path.stat().st_mode & 0o777 == 0o600
    assert "unlock-secret" not in watcher.status_path.read_text()

    host.flags.add("unlock")
    clock.t += 60
    await watcher.cycle(lab(watcher))
    m = snapshot(watcher)
    assert m["state"] == "ready" and m["waiting"] == [] and m["failing"] == []


async def test_status_file_shows_failing_jobs_through_backoff(setup, config_path: Path):
    watcher, host, sink, clock, _ = setup
    config_path.write_text(CONFIG.replace("run: set net", "run: fail"))
    await watcher.maybe_reload()
    host.flags.add("unlock")

    await watcher.cycle(lab(watcher))
    m = snapshot(watcher)
    net = m["jobs"][-1]
    assert m["failing"] == ["net"] and net["status"] == "failed"
    assert net["failures"] == 1 and net["retry_at"] == clock.t + 120

    clock.t += 60  # inside the backoff window: not retried, still failing
    await watcher.cycle(lab(watcher))
    m = snapshot(watcher)
    net = m["jobs"][-1]
    assert net["status"] == "skipped" and net["failing"] and m["failing"] == ["net"]

    host.flags.add("net")  # fixed by hand: no longer failing
    await watcher.cycle(lab(watcher))
    assert snapshot(watcher)["failing"] == []


async def test_status_file_offline_and_disabled(setup, config_path: Path):
    watcher, host, sink, clock, _ = setup
    host.reachable = False
    await watcher.cycle(lab(watcher))
    m = snapshot(watcher)
    assert (m["state"], m["reachable"], m["jobs"]) == ("offline", False, [])
    assert m["error"]

    disabled = CONFIG.replace("    user: root\n", "    user: root\n    enabled: false\n")
    config_path.write_text(disabled)
    await watcher.maybe_reload()
    assert watcher.snapshot_document()["machines"] == []


# --------------------------------------------------------------------------- notifiers


async def test_ntfy_payload_and_auth(env):
    sink = Sink()
    async with httpx.AsyncClient(transport=httpx.MockTransport(sink.handler)) as client:
        n = NtfyNotifier(
            "ntfy",
            {"url": "https://ntfy.example/", "topic": "t", "token": "env:FL_NTFY_TOKEN",
             "tags": ["homelab"]},
            client,
            SecretResolver(interactive=False),
        )  # fmt: skip
        await n.send(Event("job_failed", "lab", "lab: x failed", "boom"))
    (req,) = sink.requests
    assert str(req.url) == "https://ntfy.example/"
    assert req.headers["authorization"] == "Bearer tk_ntfy_secret"
    assert json.loads(req.content) == {
        "topic": "t",
        "title": "lab: x failed",
        "message": "boom",
        "priority": 4,
        "tags": ["x", "homelab"],
    }


async def test_webhook_payload_and_headers(env):
    sink = Sink()
    async with httpx.AsyncClient(transport=httpx.MockTransport(sink.handler)) as client:
        n = WebhookNotifier(
            "hook",
            {"url": "https://hooks.example/x", "method": "put",
             "headers": {"X-Token": "env:FL_HOOK_TOKEN", "X-Plain": "literal"}},
            client,
            SecretResolver(interactive=False),
        )  # fmt: skip
        await n.send(Event("ready", "lab", "lab is ready", "done", boot_id=BOOT_A))
    (req,) = sink.requests
    assert req.method == "PUT"
    assert req.headers["x-token"] == "hook-secret"
    assert req.headers["x-plain"] == "literal"
    body = json.loads(req.content)
    assert body["source"] == "firstlight"
    assert (body["event"], body["machine"], body["boot_id"]) == ("ready", "lab", BOOT_A)


async def test_hub_filters_by_event_and_survives_errors():
    from firstlight.config import NotifierCfg

    got = []

    class Ok:
        async def send(self, e):
            got.append(e.kind)

        async def aclose(self):
            pass

    class Broken(Ok):
        async def send(self, e):
            raise RuntimeError("secret-token leaked in error")

    hub = NotifierHub(
        [
            (NotifierCfg("x", "ok", events=frozenset({"ready"})), Ok()),
            (NotifierCfg("x", "broken"), Broken()),
        ],
        redact=lambda s: s.replace("secret-token", "***"),
    )
    assert await hub.emit(Event("job_failed", "lab", "t", "m")) is False
    assert got == []
    assert await hub.emit(Event("new_boot", "lab", "t", "m")) is False
    hub.notifiers.pop()
    assert await hub.emit(Event("ready", "lab", "t", "m")) is True
    assert got == ["ready"]


def test_mqtt_is_a_stub():
    from firstlight.notify.mqtt import HomeAssistantPublisher

    with pytest.raises(NotImplementedError):
        HomeAssistantPublisher("ha", {})


# --------------------------------------------------------------------------- CLI & unit


def test_packaged_unit_matches_contrib():
    contrib = Path(__file__).parents[1] / "contrib/systemd/firstlight-watch.service"
    assert unit_text() == contrib.read_text()
    assert "ExecStart=%h/.local/bin/fl watch" in unit_text()
    assert "ExecStart=/opt/fl/bin/fl watch" in unit_text("/opt/fl/bin/fl")


def test_cli_watch_once(config_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env):
    # no notifiers: this test is about exit codes, not delivery
    no_notifiers = re.sub(r"notifiers:\n(?:  .*\n)+", "", CONFIG)
    assert "ntfy" not in no_notifiers
    config_path.write_text(no_notifiers)
    host = FakeHost(flags={"unlock", "mount", "containers", "net"})
    monkeypatch.setattr(STATE, "connector_factory", lambda: FakeConnector({"lab": host}))
    r = CliRunner().invoke(app, ["watch", "--once"])
    assert r.exit_code == 0, r.output
    host.flags.discard("unlock")
    r = CliRunner().invoke(app, ["watch", "--once"])
    assert r.exit_code == 3
    assert not (tmp_path / "state" / "status.json").exists()  # owned by the daemon


def test_print_unit_keeps_symlinked_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    link = Path.home() / ".local/bin/fl"
    monkeypatch.setattr("sys.argv", [str(link), "watch", "--print-unit"])
    r = CliRunner().invoke(app, ["watch", "--print-unit"])
    assert "ExecStart=%h/.local/bin/fl watch" in r.stdout
    monkeypatch.setattr("sys.argv", ["/opt/venv/bin/fl"])
    r = CliRunner().invoke(app, ["watch", "--print-unit"])
    assert "ExecStart=/opt/venv/bin/fl watch" in r.stdout

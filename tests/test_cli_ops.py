import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from firstlight.cli.app import app
from firstlight.cli.context import STATE
from firstlight.lock import LockedError, machine_lock
from tests.fakes import FakeConnector, FakeHost

runner = CliRunner()

CONFIG = """\
machines:
  lab:
    host: lab.ts.net
    user: root
    jobs:
      - name: unlock
        check: test unlock
        run: set-if-stdin unlock pa55
        secret: env:FL_TEST_KEY
        mode: manual
      - name: mount
        after: [unlock]
        check: test mount
        run: set mount
  nas:
    host: nas.ts.net
    user: root
    jobs:
      - name: ok
        check: test ok
        run: set ok
  old:
    host: old.ts.net
    user: root
    enabled: false
"""


@pytest.fixture
def hosts(config_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, FakeHost]:
    config_path.write_text(CONFIG)
    hosts = {"lab": FakeHost(), "nas": FakeHost(flags={"ok"}), "old": FakeHost(reachable=False)}
    monkeypatch.setattr(STATE, "connector_factory", lambda: FakeConnector(hosts))
    monkeypatch.setenv("FL_TEST_KEY", "pa55")
    return hosts


def fl(*args: str):
    return runner.invoke(app, list(args))


def test_status_json_and_exit_codes(hosts):
    r = fl("status", "--json")
    data = {m["machine"]: m for m in json.loads(r.stdout)}
    assert set(data) == {"lab", "nas"}  # disabled machines are skipped
    assert data["lab"]["state"] == "pending"
    assert data["lab"]["jobs"][1]["status"] == "skipped"
    assert data["nas"]["state"] == "ready"
    assert data["lab"]["boot_id"] == hosts["lab"].boot_id
    assert r.exit_code == 4

    assert fl("status", "nas").exit_code == 0
    r = fl("status", "old")  # explicitly named: evaluated even though disabled
    assert r.exit_code == 5
    assert "offline" in r.stdout


def test_status_human_output(hosts):
    r = fl("status", "lab")
    assert "lab" in r.stdout and "pending" in r.stdout
    assert "blocked by unlock" in r.stdout


def test_run_manual_job_needs_yes_without_tty(hosts):
    r = fl("run", "lab")
    assert r.exit_code == 4
    assert "pending" in r.stdout
    assert hosts["lab"].run_commands() == []


def test_run_yes_bootstraps_with_secret_on_stdin(hosts):
    r = fl("run", "lab", "--yes")
    assert r.exit_code == 0, r.output
    assert hosts["lab"].flags == {"unlock", "mount"}
    assert "pa55" not in r.output
    r = fl("status", "lab", "--json")
    assert json.loads(r.stdout)[0]["state"] == "ready"


def test_run_dry_run_json(hosts):
    r = fl("run", "lab", "--dry-run", "--json")
    data = json.loads(r.stdout)
    assert [j["status"] for j in data["jobs"]] == ["would-run", "would-run"]
    assert hosts["lab"].run_commands() == []


def test_run_unknown_job_option(hosts):
    r = fl("run", "lab", "--only", "nope")
    assert r.exit_code == 2
    assert "no job(s) nope" in r.stderr
    assert fl("run", "ghost").exit_code == 2


def test_run_offline(hosts):
    hosts["lab"].reachable = False
    r = fl("run", "lab", "--yes")
    assert r.exit_code == 5


def test_run_refuses_when_locked(hosts):
    with machine_lock("lab"):
        with pytest.raises(LockedError), machine_lock("lab", wait=0):
            pass
        r = runner.invoke(app, ["run", "lab", "--yes"])
    # the CLI waits up to 5 s, then exits 1 with a clear message
    assert r.exit_code == 1
    assert "busy" in r.stderr

from __future__ import annotations

from pathlib import Path

import pytest

EXAMPLE_CONFIG = """\
# my homelab
settings:
  poll_interval: 30
machines:
  lab:
    host: lab.tailnet-name.ts.net   # tailscale
    user: root
    mac: "aa:bb:cc:dd:ee:ff"
    jobs:
      - name: unlock-secure
        check: '[ "$(zfs get -H -o value keystatus tank/secure)" = available ]'
        run: zfs load-key tank/secure
        secret: "cmd:op read op://homelab/tank-secure/password"
        mode: manual
      # mount after unlock
      - name: mount-secure
        after: [unlock-secure]
        check: '[ "$(zfs get -H -o value mounted tank/secure)" = yes ]'
        run: zfs mount tank/secure
        mode: auto
"""


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Never touch the real ~/.config or ~/.local/state from tests."""
    monkeypatch.setenv("FIRSTLIGHT_CONFIG", str(tmp_path / "config.yaml"))
    monkeypatch.setenv("FIRSTLIGHT_STATE_DIR", str(tmp_path / "state"))


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    return tmp_path / "config.yaml"


@pytest.fixture
def example_config(config_path: Path) -> Path:
    config_path.write_text(EXAMPLE_CONFIG)
    return config_path

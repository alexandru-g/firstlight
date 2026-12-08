"""Default locations for config and state, XDG-aware and overridable by env vars."""

from __future__ import annotations

import os
from pathlib import Path

CONFIG_ENV = "FIRSTLIGHT_CONFIG"
STATE_DIR_ENV = "FIRSTLIGHT_STATE_DIR"


def _xdg(var: str, fallback: str) -> Path:
    value = os.environ.get(var)
    if value and os.path.isabs(value):
        return Path(value)
    return Path.home() / fallback


def default_config_path() -> Path:
    if env := os.environ.get(CONFIG_ENV):
        return Path(env).expanduser()
    return _xdg("XDG_CONFIG_HOME", ".config") / "firstlight" / "config.yaml"


def state_dir() -> Path:
    if env := os.environ.get(STATE_DIR_ENV):
        return Path(env).expanduser()
    return _xdg("XDG_STATE_HOME", ".local/state") / "firstlight"

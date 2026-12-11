"""The OS settings file: ``wake_config.json`` in the OS data directory, one file under one lock.

The language mode, the wake push switches and three wake fields nothing acts on any
more (kept since the scheduled wakes were retired) share it; every read-modify-write
goes through ``edit_config`` so they never overwrite each other. The functions
block on file IO: request handlers call them through ``asyncio.to_thread``.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from pathlib import Path

from aiteam.atomic_write import write_text_atomically
from aiteam.paths import os_data_dir

_LOCK = threading.RLock()

_DEFAULTS = {
    "interval": "30m",
    "prompt_template": "你好，请检查当前项目状态，查看任务墙上是否有待处理的任务，并继续推进工作。",
    "autonomy_level": "consult",
}


def config_path() -> Path:
    """The settings file, alongside the database in the OS data directory."""
    return os_data_dir() / "wake_config.json"


def load_config() -> dict:
    """The stored settings, or the defaults when the file is missing or unreadable."""
    with _LOCK:
        try:
            config = json.loads(config_path().read_text(encoding="utf-8"))
            if isinstance(config, dict):
                return config
        except (OSError, UnicodeError, ValueError):
            pass
    return dict(_DEFAULTS)


def save_config(config: dict) -> None:
    with _LOCK:
        path = config_path()
        path.parent.mkdir(parents=True, exist_ok=True)  # the data directory itself exists already
        write_text_atomically(path, json.dumps(config, ensure_ascii=False, indent=2))


def edit_config(change: Callable[[dict], None]) -> dict:
    """Read the stored settings, let ``change`` edit them in place, store and return them."""
    with _LOCK:
        config = load_config()
        change(config)
        save_config(config)
        return config


def update_config(values: dict) -> dict:
    """Merge ``values`` into the stored settings and return what was stored."""
    return edit_config(lambda config: config.update(values))

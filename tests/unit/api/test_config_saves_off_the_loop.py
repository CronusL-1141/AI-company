"""A config save that waits on the disk leaves the API answering.

On Windows a replace whose target another process holds is retried for up to
managed_paths.REPLACE_WAIT seconds. The two routes that save a file under the Claude
Code config folder (an agent template, the default model) must do that wait off the
event loop: while one is held, /api/health still answers. The held write here is a
stand-in for that retry: it waits until health has answered, or gives up after
_GIVE_UP seconds (only a save that holds the loop ever waits that long).
"""

from __future__ import annotations

import asyncio
import json
import threading

import httpx
import pytest
from fastapi import FastAPI

from aiteam.api.routes import agents_config, health, models
from aiteam.services import managed_paths

_GIVE_UP = 3.0


@pytest.fixture()
def own(monkeypatch, tmp_path):
    folder = tmp_path / "own"
    folder.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(folder))
    monkeypatch.setenv("AITEAM_DATA_DIR", str(tmp_path / "data"))
    return folder


SAVES = [
    pytest.param("/api/agents-config/mine.md", {"name": "mine", "prompt": "hello"},
                 lambda own: (own / "agents" / "mine.md").read_text(encoding="utf-8").endswith("hello"),
                 id="agent-template"),
    pytest.param("/api/models/default", {"model": "some-model"},
                 lambda own: json.loads((own / "settings.json").read_text(encoding="utf-8"))["model"] == "some-model",
                 id="default-model"),
]


@pytest.mark.parametrize(("path", "body", "saved"), SAVES)
async def test_health_answers_while_a_save_waits_on_the_disk(own, monkeypatch, path, body, saved):
    entered, health_answered = threading.Event(), threading.Event()
    saw_health: list[bool] = []
    write = managed_paths.write_bytes

    def held_write(*args, **kwargs):
        entered.set()
        saw_health.append(health_answered.wait(_GIVE_UP))
        return write(*args, **kwargs)

    monkeypatch.setattr(managed_paths, "write_bytes", held_write)
    app = FastAPI()
    for module in (health, agents_config, models):
        app.include_router(module.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        save = asyncio.create_task(client.put(path, json=body))
        assert await asyncio.to_thread(entered.wait, _GIVE_UP)
        answer = await client.get("/api/health")
        health_answered.set()
        response = await save

    assert answer.status_code == 200 and answer.json()["status"] == "ok"
    assert saw_health == [True], "health waited for the save: the write held the event loop"
    assert response.status_code == 200
    assert saved(own)  # read back from disk


# ------------------------------------------------------------------ one save at a time per file
#
# Off the loop, two saves of the same file can run at once. Each reads the whole file,
# edits it and writes it back, so they must take turns: a second save that read
# before the first one wrote would report and back up a value that is already gone,
# and the first one's late write would land over the second's.


class _AnnouncingLock:
    """The route's lock, saying when a second save arrives at it (and is about to wait)."""

    def __init__(self, arrived: threading.Event) -> None:
        self._lock, self._callers, self._arrived = threading.Lock(), 0, arrived

    def __enter__(self) -> None:
        self._callers += 1
        if self._callers == 2:
            self._arrived.set()
        self._lock.acquire()

    def __exit__(self, *exc) -> None:
        self._lock.release()


async def _overlapping_saves(monkeypatch, path: str, first: dict, second: dict, lock_seam):
    """Hold the first save in its write, start the second, let the first finish: both answers.

    The second save has "arrived" once it waits on the lock or, with no lock, once its
    write is done; only then is the first write let through (without the lock it then
    lands last, deterministically).
    """
    first_writing, second_arrived, release_first = threading.Event(), threading.Event(), threading.Event()
    writes = []
    write = managed_paths.write_bytes

    def held_write(*args, **kwargs):
        writes.append(args[1])
        if len(writes) > 1:
            write(*args, **kwargs)
            second_arrived.set()
            return None
        first_writing.set()
        release_first.wait(_GIVE_UP)
        return write(*args, **kwargs)

    monkeypatch.setattr(managed_paths, "write_bytes", held_write)
    lock_seam(_AnnouncingLock(second_arrived))
    app = FastAPI()
    for module in (agents_config, models):
        app.include_router(module.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        earlier = asyncio.create_task(client.put(path, json=first))
        assert await asyncio.to_thread(first_writing.wait, _GIVE_UP)
        later = asyncio.create_task(client.put(path, json=second))
        assert await asyncio.to_thread(second_arrived.wait, _GIVE_UP)
        release_first.set()
        return (await earlier).json(), (await later).json()


async def test_default_model_saves_take_turns(own, monkeypatch):
    """Saved A then B, overlapping: B reports A as previous and its backup holds A."""
    settings = own / "settings.json"
    settings.write_text(json.dumps({"model": "initial"}), encoding="utf-8")
    first, second = await _overlapping_saves(
        monkeypatch, "/api/models/default", {"model": "model-a"}, {"model": "model-b"},
        lambda lock: monkeypatch.setattr(models, "_SETTINGS_LOCK", lock))

    assert first["data"]["previous"] == "initial"
    assert second["data"]["previous"] == "model-a"
    assert json.loads((own / "settings.json.bak-aiteam").read_text(encoding="utf-8"))["model"] == "model-a"
    assert json.loads(settings.read_text(encoding="utf-8"))["model"] == "model-b"  # read back from disk


async def test_template_saves_take_turns(own, monkeypatch):
    """Two overlapping saves of one template: the later one is what stays on disk.

    The route takes the whole form, every field from the latest body, so taking turns
    means saves land in the order they arrived; without it the earlier save's write
    lands last and the later edit is lost.
    """
    first, second = await _overlapping_saves(
        monkeypatch, "/api/agents-config/mine.md",
        {"name": "mine", "description": "first edit", "prompt": "first"},
        {"name": "mine", "description": "second edit", "model": "opus", "prompt": "second"},
        lambda lock: monkeypatch.setattr(agents_config, "_template_lock", lambda filename: lock))

    assert first["data"]["description"] == "first edit" and second["data"]["description"] == "second edit"
    saved = (own / "agents" / "mine.md").read_text(encoding="utf-8")
    assert "description: second edit" in saved and "model: opus" in saved and saved.endswith("second")

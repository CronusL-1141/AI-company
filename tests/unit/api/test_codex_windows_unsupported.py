from types import SimpleNamespace
from uuid import uuid4

import httpx
from fastapi import FastAPI

from aiteam.api import codex_vscode, codex_windows
from aiteam.api.channel_identity import ensure_identity
from aiteam.api.deps import get_repository
from aiteam.api.routes.channel_identities import router
from aiteam.storage.channel_identities import ChannelIdentityStore
from aiteam.storage.engine_pool import engine_pool
from aiteam.storage.repository import StorageRepository
from aiteam.types import HarnessId


async def test_windows_roster_with_observed_codex_host_still_returns_claude_sessions(tmp_path, monkeypatch):
    # Given two recorded sessions and a Windows Codex process without POSIX UIDs.
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'os.sqlite'}"
    repo = StorageRepository(db_url=db_url)
    await repo.init_db()
    try:
        project = await repo.create_project("roster", root_path=str(tmp_path))
        codex_id, claude_id = str(uuid4()), str(uuid4())
        store = ChannelIdentityStore(db_url)
        for session_id, harness in ((codex_id, HarnessId.CODEX), (claude_id, HarnessId.CLAUDE_CODE)):
            await ensure_identity(store, session_id=session_id, harness=harness, project_id=project.id,
                                  project_root=str(tmp_path), cwd=str(tmp_path))

        async def codex_hosts(self, project_id):
            return [(codex_id, 772, 100.0)]

        platform = SimpleNamespace(platform="win32")
        monkeypatch.setattr(codex_windows, "sys", platform)
        monkeypatch.setattr(codex_vscode, "sys", platform)
        monkeypatch.setattr(codex_windows, "_cached", None)
        monkeypatch.setattr(codex_windows, "psutil", SimpleNamespace(Process=lambda pid: SimpleNamespace(pid=pid)))
        monkeypatch.setattr(ChannelIdentityStore, "codex_hosts", codex_hosts)
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_repository] = lambda: repo

        # When the channel roster is requested, both sessions can still be listed.
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/channels/identities", params={"project_id": project.id,
                                                                         "include_history": True})
        assert response.status_code == 200
        data = response.json()["data"]
        states = {item["harness"]: item["presence"] for item in data["items"]}
        assert states["codex"] == "unknown"
        assert "claude-code" in states
        assert not data["codex_windows"]["native_scan_complete"]
    finally:
        await engine_pool.get_engine(db_url).dispose()

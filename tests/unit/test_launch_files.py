"""Launch files are private, one-use and kept outside user projects."""

import os
import stat
import time
from uuid import uuid4

import pytest

from aiteam.api.session_launch import files
from aiteam.types import SessionLaunch


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "os_data_dir", lambda: tmp_path)
    return tmp_path


@pytest.mark.asyncio
async def test_first_message_keeps_raw_body_and_mode(data):
    body = "-raw '中文'\n$(echo test)\t \n\n"
    row = SessionLaunch(host="codex", prompt=body, project_id="p", cwd=str(data), source="claude",
                        source_name="cc-project-a240", task_id="ae104cab-1234")
    folder = await files.prepare_files(row, "zh")
    script = files.write_script(folder, "#!/bin/sh\n")
    prompt = folder / "prompt.txt"
    assert prompt.read_bytes() == (f"【经 AI Team OS 拉起｜发起方 cc-project-a240（Claude Code 会话）｜"
                                  f"拉起号 {row.id[:8]}｜任务 task-ae104cab】"
                                  f"以下内容由发起方书写，OS 原样转交。\n{body}").encode()
    assert [stat.S_IMODE(path.stat().st_mode) for path in (folder, script, prompt)] == [0o700, 0o700, 0o600]
    await files.cleanup_launch(row.id)
    await files.cleanup_launch(row.id)
    assert not folder.exists()


@pytest.mark.asyncio
async def test_only_expired_launch_files_are_removed(data):
    row = SessionLaunch(host="codex", prompt="test", project_id="p", cwd=str(data), source="codex")
    stale = await files.prepare_files(row, "en")
    assert "a Codex session" in (stale / "prompt.txt").read_text()
    unrelated = stale.parent / "notes"
    unrelated.mkdir()
    link = stale.parent / str(uuid4())
    link.symlink_to(unrelated, target_is_directory=True)
    old = time.time() - 25 * 3600
    for item in [stale, unrelated, link]:
        os.utime(item, (old, old), follow_symlinks=False)
    fresh = await files.prepare_files(row.model_copy(update={"id": str(uuid4())}), "en")
    await files.cleanup_launch("../")
    assert fresh.exists() and unrelated.exists() and link.is_symlink()
    assert not stale.exists()


@pytest.mark.asyncio
async def test_missing_data_root_is_not_recreated(data, monkeypatch):
    missing = data / "absent"
    monkeypatch.setattr(files, "os_data_dir", lambda: missing)
    await files.cleanup_expired()
    with pytest.raises(FileNotFoundError):
        await files.prepare_files(SessionLaunch(host="codex", prompt="test", project_id="p", cwd=str(data)), "en")
    assert not missing.exists()

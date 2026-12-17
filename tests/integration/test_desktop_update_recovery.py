"""Hard process exits at the program, host journal, and per-profile publication boundaries."""

import json
import os
import runpy
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from unit.desktop.payload_fixture import SelfChecks, build_payload
from unit.desktop.test_codex_adapter import MATERIALS

import install
from aiteam import paths, runtime
from aiteam.desktop import adapters, layout, maintenance, program_state, selection, settings
from aiteam.desktop.install import window_installation
from aiteam.runtime import registry
from aiteam.types import RuntimeStatus
from desktop.build import write_resources

ROOT = Path(__file__).resolve().parents[2]


def _release(seed: Path, build: str) -> None:
    version = build_payload(seed, build)
    materials = version / "materials"
    inputs = [*MATERIALS, "install.py", "plugin/hooks", "src/aiteam/hooks"]
    for name in inputs:
        source, target = ROOT / name, materials / name
        target.parent.mkdir(exist_ok=True, parents=True)
        if source.is_dir():
            shutil.copytree(source, target, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copyfile(source, target)
    for name in ("plugin/hooks/send_event.py", "plugin/harness/codex/hooks/send_event_codex.py"):
        with (materials / name).open("a", encoding="utf-8") as stream:
            stream.write(f"\n# {build}\n")
    metadata = layout.read_object(version / "build.json")
    release = install.hook_release(materials, version=metadata["version"])
    policy = runpy.run_path(str(materials / "scripts/codex_adapter.py"), run_name="_aiteam_desktop_codex_policy")
    metadata["hook_releases"] = {"cc": release.name, "codex": policy["hook_release"](materials).name}
    (version / "build.json").write_text(json.dumps(metadata))
    write_resources(version)


_CRASH = """
import os, sys
from pathlib import Path
import pytest
from unit.desktop.payload_fixture import SelfChecks
from aiteam import runtime
from aiteam.desktop import adapters, maintenance, program_state
from aiteam.runtime import registry
from aiteam.types import RuntimeStatus
status = RuntimeStatus.model_validate_json(sys.argv[1])
runtime.inspect = lambda **kw: status
runtime.apply = lambda *a, **kw: sys.exit("offline service must not start")
SelfChecks(pytest.MonkeyPatch())
cut = sys.argv[2]
def crash_after(call, point):
    def wrapped(*args, **kw):
        result = call(*args, **kw)
        if point(*args, **kw) == cut:
            os._exit(93)
        return result
    return wrapped
program_state.write = crash_after(program_state.write,
    lambda root, name, record: record.step if name == program_state.OPERATION and record else name)
registry.switch_provider = crash_after(registry.switch_provider, lambda *a, **kw: "registered-provider")
adapters.execute = crash_after(adapters.execute,
    lambda target, action, phase, op: target.host + "-" + phase)
maintenance.run("update", payload=Path(sys.argv[3]))
"""


@pytest.mark.parametrize("stage", [
    "prepare", "cc-prepare", "codex-prepare", "stopping", "select", "registered-provider",
    "publish", "cc-commit", "codex-commit", "finish", "cc-finish", "codex-finish", "resume",
])
def test_repair_from_durable_files_after_abrupt_exit(tmp_path, monkeypatch, stage):
    tmp_path = tmp_path.resolve()
    home = tmp_path / "user"
    data = tmp_path / "data"
    database = data / "tasks.db"
    data.mkdir()
    with closing(sqlite3.connect(database)) as db:
        db.execute("CREATE TABLE durable (data TEXT)")
        db.execute("INSERT INTO durable VALUES ('survive')")
        db.commit()
    previous_db = database.read_bytes()
    app = tmp_path / "application"
    app.touch()
    original, update = tmp_path / "first", tmp_path / "second"
    _release(original, "one")
    _release(update, "two")
    for name in ("HOME", "USERPROFILE", "LOCALAPPDATA", "XDG_DATA_HOME", "TMPDIR", "TMP", "TEMP"):
        monkeypatch.setenv(name, str(home))
    for name, value in {
        "AITEAM_DATA_DIR": data, "AITEAM_DB_PATH": database, "AITEAM_DESKTOP_ROOT": original,
        "AITEAM_DESKTOP_VERSION_DIR": original / "versions/one", "AITEAM_BUILD_ID": "one",
        "CODEX_HOME": home / "codex", "CLAUDE_CONFIG_DIR": home / "cc",
    }.items():
        monkeypatch.setenv(name, str(value))
    monkeypatch.delenv("AITEAM_API_URL", raising=False)
    for folder in (paths.own_cc_config_dir(), paths.codex_home()):
        folder.mkdir(parents=True)
    monkeypatch.chdir(home)
    status = RuntimeStatus(ok=True, state="stopped", url=paths.api_url_for(46377), port=46377, db_path=str(database))
    paths.api_port_file().write_text(str(status.port))
    monkeypatch.setattr(runtime, "inspect", lambda **_: status)
    monkeypatch.setattr(runtime, "apply", lambda *_a, **_kw: pytest.fail("offline service was started"))
    root = window_installation(app, explicit=True)
    status.provider = selection.package(layout.selected_version(root))
    registry.save(database, status, configured_url=status.url)
    targets = [adapters.select("cc", home / "cc"), adapters.select("codex", home / "codex", hooks_only=True)]
    adapters.change(targets, "connect")
    registered = [home / "cc/settings.json", home / "codex/hooks.json"]
    commands = [path.read_bytes() for path in registered]
    code = os.pathsep.join([str(ROOT / "src"), str(ROOT / "tests")])
    child = subprocess.run(
        [sys.executable, "-B", "-c", _CRASH, status.model_dump_json(), stage, str(update)],
        env={**os.environ, "PYTHONPATH": code}, cwd=home, timeout=60, capture_output=True,
    )
    assert child.returncode == 93, child.stderr
    assert program_state.pending(root)
    if stage == "registered-provider":
        assert registry.load(database).paused
    expected = "one" if stage in ("prepare", "cc-prepare", "codex-prepare") else "two"
    checks = SelfChecks(monkeypatch)
    assert maintenance.run("repair")["build_id"] == expected
    assert not checks.checked, "the release passed its own check before the service was touched"
    assert not program_state.pending(root) and not adapters.pending(root)
    active = layout.selected_version(root)
    assert active.name == expected
    assert selection.owns(root, registry.load(database).provider)
    assert not registry.load(database).paused
    assert not (root / "program-selection.json").exists()
    releases = layout.read_object(active / "build.json")["hook_releases"]
    for item in adapters.registered(root):
        result = settings.profile_status(item)
        assert result.ok and result.hook_version == releases[item.host], result
    assert [path.read_bytes() for path in registered] == commands
    assert database.read_bytes() == previous_db

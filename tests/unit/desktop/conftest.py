"""An isolated home and program payload for desktop tests."""

import json

import pytest
from unit.desktop.payload_fixture import native_entry, service_package

from aiteam import __version__


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    import api_stand_in

    from aiteam.runtime import inspection

    monkeypatch.setattr(inspection, "DEFAULT_API_PORT", api_stand_in.free_port())
    for name in ("HOME", "USERPROFILE", "LOCALAPPDATA", "XDG_DATA_HOME", "CODEX_HOME",
                 "CLAUDE_CONFIG_DIR", "TMPDIR", "TMP", "TEMP"):
        monkeypatch.setenv(name, str(tmp_path))
    for name in ("AITEAM_DESKTOP_ROOT", "AITEAM_DESKTOP_VERSION_DIR", "AITEAM_BUILD_ID",
                 "AITEAM_DATA_DIR", "AITEAM_DB_PATH", "AITEAM_API_URL", "CLAUDE_PLUGIN_ROOT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def package(sandbox, monkeypatch):
    from aiteam.desktop import layout
    from desktop.build import write_resources

    root = sandbox / "安装 介质"
    version = root / "versions" / "1.0-mac"
    (version / "dashboard/assets").mkdir(parents=True)
    (version / "dashboard/index.html").write_text('<script type="module" src="/assets/app.js"></script>')
    (version / "dashboard/assets/app.js").write_text("app()")
    (version / "materials").mkdir()
    (version / "materials/install.py").write_text("print('fixture')")
    python = layout.interpreter(version)
    python.parent.mkdir(parents=True, exist_ok=True)
    native_entry(python, b"python")
    service_package(version)
    (root / "CURRENT").write_bytes(f"{version.name}\r\n".encode())
    for name in layout.ENTRIES:
        native_entry(layout.executable(root, name), name.encode())
    (version / "build.json").write_text(json.dumps({
        "schema": 1, "build_id": version.name, "version": __version__, "target": layout.native_target(),
        "python_version": "3.12.16",
    }))
    monkeypatch.setenv("AITEAM_DESKTOP_ROOT", str(root))
    monkeypatch.setenv("AITEAM_DESKTOP_VERSION_DIR", str(version))
    monkeypatch.setenv("AITEAM_BUILD_ID", version.name)
    write_resources(version)
    return version

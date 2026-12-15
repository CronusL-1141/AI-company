"""A desktop MCP registration participates in notices without blocking desktop startup."""

from __future__ import annotations

import json
import os
from pathlib import Path

from aiteam.desktop import layout
from aiteam.runtime.legacy_entries import cc_mcp_registrations, find_legacy_entries, find_startup_entries
from tests.unit.desktop.payload_fixture import build_payload


def test_cc_desktop_mcp_is_a_client_only_for_its_bound_database(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE", "LOCALAPPDATA", "XDG_DATA_HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR"):
        monkeypatch.setenv(key, str(tmp_path / key))
    program = layout.user_root()
    version = build_payload(program, "1.18.2-test")
    runtime = version / "python"
    code = runtime / ("Lib/site-packages" if os.name == "nt" else "lib/python3.12/site-packages")
    mcp = code / "aiteam" / "mcp"
    mcp.mkdir(parents=True)
    (mcp.parent / "__init__.py").write_text('__version__ = "1.18.2"\n', encoding="utf-8")
    (mcp / "server.py").touch()
    database = tmp_path / "data" / "db.sqlite"
    database.parent.mkdir()
    (program / "installation.json").write_text(json.dumps({
        "schema": 1, "initialized": False, "data_dir": str(database.parent),
        "database": str(database), "executable": str(tmp_path / "window"),
    }), encoding="utf-8")
    config = Path(os.environ["CLAUDE_CONFIG_DIR"])
    config.mkdir()
    global_file = config / ".claude.json"
    mcp_entry = {"command": str(layout.executable(program, "aiteam")), "args": ["mcp"]}
    document = {"mcpServers": {"ai-team-os": mcp_entry}}
    global_file.write_text(json.dumps(document), encoding="utf-8")

    assert cc_mcp_registrations(config, db_path=database) == ((code.resolve(), "cc_package"),)
    assert cc_mcp_registrations(config, db_path=database.with_name("other.sqlite")) == ()
    assert find_legacy_entries(db_path=database) == ()
    assert find_startup_entries(db_path=database) == ()

    mcp_entry["env"] = {"AITEAM_API_URL": "http://127.0.0.1:39181"}
    global_file.write_text(json.dumps(document), encoding="utf-8")
    assert cc_mcp_registrations(config, db_path=database) == ()
    assert cc_mcp_registrations(config, db_path=database, api_url="http://localhost:39181") == (
        (code.resolve(), "cc_package"),
    )
    mcp_entry["enabled"] = False
    global_file.write_text(json.dumps(document), encoding="utf-8")
    assert cc_mcp_registrations(config) == ()

"""Upgrade facts between two commits (scripts/release_facts.py) and the published generation
baseline (scripts/release_baseline.py)."""

from __future__ import annotations

import fnmatch
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from testlib import git, script_module

ROOT = Path(__file__).resolve().parents[3]
release_facts = script_module("release_facts")

ROUTES = '''from fastapi import APIRouter
router = APIRouter(prefix="/api/things")

@router.get("")
async def list_things(): ...

@router.delete("/{thing_id}")
async def drop_thing(): ...
'''
TOOLS = '''def register(mcp):
    @mcp.tool()
    def thing_list(): ...

    @mcp.tool(name="thing_get")
    def get(): ...
'''
APP = '''import typer
from aiteam.cli.commands import thing_cmd
app = typer.Typer()

@app.command("mcp")
def mcp(): ...

app.add_typer(thing_cmd.app, name="thing")
'''
THING_CMD = '''import typer
app = typer.Typer()

@app.command()
def show_all(): ...
'''
CC_HOOKS = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "python3 'x/hooks/stop_guard.py'"}]}]}}
CODEX_HOOKS = {"hooks": {"PreToolUse": [{"hooks": [{"command": "'{{CODEX_HOOKS_DIR}}/send_event_codex.py' Pre"}]}]}}
PYPROJECT = '[project]\nname = "x"\ndependencies = ["aiosqlite>=0.20.0", "typer>=0.9"]\n'
CONNECTION = 'COLUMNS_TO_ENSURE = [("tasks", "a", "TEXT")]\n'


def _contract(generation: int, routes: dict) -> str:
    return json.dumps({"contract": {"current": generation, "oldest_client": 1}, "reason": "", "routes": routes})


SHAPE = {"GET /api/things": {}, "GET /api/things out 200": {"media": ["application/json"], "required": True},
         "DELETE /api/things/{thing_id}": {}}
BASE = {
    "src/aiteam/api/routes/things.py": ROUTES, "src/aiteam/mcp/tools/things.py": TOOLS, "src/aiteam/cli/app.py": APP,
    "src/aiteam/cli/commands/thing_cmd.py": THING_CMD, "plugin/hooks/hooks.json": json.dumps(CC_HOOKS),
    "plugin/harness/codex/hooks.json": json.dumps(CODEX_HOOKS), "plugin/harness/codex/hooks/send_event_codex.py": "a\n",
    "pyproject.toml": PYPROJECT, "src/aiteam/storage/connection.py": CONNECTION, "install.py": "print(1)\n",
    "scripts/api_contract.json": _contract(1, SHAPE),
    "scripts/schema_generation.json": json.dumps({"generation": 1, "migration_digest": "a", "reason": "r"}),
    "scripts/released_generations.json": json.dumps({"released_version": "0.9.0", "api_contract": None,
                                                     "schema_generation": None}),
}


def _commit(repo: Path, files: dict[str, str | None]) -> str:
    for relative, text in files.items():
        path = repo / relative
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--allow-empty", "-m", "change")
    return git(repo, "rev-parse", "HEAD").strip()


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q")
    (tmp_path / "scripts").mkdir()
    shutil.copy2(ROOT / "scripts" / "check_api_contract.py", tmp_path / "scripts")
    _commit(tmp_path, BASE)
    git(tmp_path, "tag", "v1.0.0")
    return tmp_path


def test_each_kind_of_upgrade_fact_is_listed(repo: Path) -> None:
    candidate = _commit(repo, {
        "src/aiteam/api/routes/things.py": ROUTES.replace("@router.delete", "@router.post"),
        "src/aiteam/mcp/tools/things.py": TOOLS.replace('name="thing_get"', 'name="thing_fetch"'),
        "src/aiteam/cli/commands/thing_cmd.py": THING_CMD + '\n@app.command("check")\ndef check(): ...\n'
                                                '\napp.command("export")(other.export_file)\n',
        "plugin/hooks/hooks.json": json.dumps({"hooks": {}}),
        "plugin/harness/codex/hooks.json": json.dumps({"hooks": {}}),
        "plugin/harness/codex/hooks/send_event_codex.py": "b\n",
        "pyproject.toml": PYPROJECT.replace("0.20.0", "0.22.1"),
        "src/aiteam/storage/connection.py": CONNECTION.replace(']', ', ("tasks", "b", "TEXT")]'),
        "install.py": "print(2)\n",
        "scripts/schema_generation.json": json.dumps({"generation": 1, "migration_digest": "b", "reason": "r"}),
    })
    found = release_facts.facts(release_facts.Repo(repo), "v1.0.0", candidate)
    assert found["routes"] == {"removed": ["DELETE /api/things/{thing_id}"], "added": ["POST /api/things/{thing_id}"]}
    assert found["mcp_tools"] == {"removed": ["thing_get"], "added": ["thing_fetch"]}
    assert found["cli_commands"]["added"] == ["aiteam thing check", "aiteam thing export"]  # either way of declaring
    assert found["cc_hooks"]["removed"] == ["Stop stop_guard.py"]
    assert found["dependencies"]["changed"] == ["python aiosqlite: aiosqlite>=0.20.0 -> aiosqlite>=0.22.1"]
    assert found["irreversible_paths"] == ["src/aiteam/storage/connection.py (COLUMNS_TO_ENSURE)", "install.py"]
    assert found["modules"]["irreversible"] and found["modules"]["upgrade_drill"]
    assert found["modules"]["codex_registration_and_scripts_together"]
    assert found["interface_breaking"] == []


def test_a_codex_command_that_becomes_a_call_is_a_changed_registration(repo: Path) -> None:
    """Codex calls the service itself: such a handler has no command, and its lock entry one digest of its own."""
    call = {"type": "mcp_tool", "server": "ai-team-os", "tool": "os_hook_event", "input": {}, "timeout": 5}
    lock = "plugin/harness/codex/hook-trust.lock"
    command = _commit(repo, {lock: json.dumps({"entries": [{"key": "pre_tool_use:0:0", "command_sha256": "sha256:a",
                                                            "command_windows_sha256": "sha256:b"}]})})
    candidate = _commit(repo, {
        "plugin/harness/codex/hooks.json": json.dumps({"hooks": {"PreToolUse": [{"hooks": [call]}]}}),
        lock: json.dumps({"entries": [{"key": "pre_tool_use:0:0", "handler_sha256": "sha256:c"}]})})
    found = release_facts.facts(release_facts.Repo(repo), command, candidate)
    assert found["codex_hooks"] == {"removed": ["PreToolUse send_event_codex.py"],
                                    "added": ["PreToolUse ai-team-os/os_hook_event"]}
    assert found["trust_lock"] == {"removed": [], "added": [],
                                   "changed": ["pre_tool_use:0:0: sha256:a -> sha256:c"]}


def test_a_quiet_change_turns_no_module_on(repo: Path) -> None:
    candidate = _commit(repo, {"README.md": "words\n"})
    modules = release_facts.facts(release_facts.Repo(repo), "v1.0.0", candidate)["modules"]
    assert not any(modules.values()), modules


def test_the_irreversible_list_is_the_triage_standards() -> None:
    """The script's list is read off docs/finding-triage-standard.md: each item of the rule names its place in
    backquotes, every place is one of the script's patterns and every pattern a place (the column backfill list
    is compared by its own name)."""
    rule = next(line for line in (ROOT / "docs" / "finding-triage-standard.md").read_text(encoding="utf-8").splitlines()
                if line.startswith("改到下列地方默认判「含」"))
    items = rule.split("：", 1)[1].split("。", 1)[0].split("；")
    assert [item for item in items if not re.search(r"`[^`]+`", item)] == []
    named = set(re.findall(r"`([^`]+)`", rule))
    assert {release_facts.COLUMNS_FILE, release_facts.COLUMNS_NAME} <= named
    places = named - {release_facts.COLUMNS_FILE, release_facts.COLUMNS_NAME}
    patterns = release_facts.IRREVERSIBLE
    assert sorted(place for place in places if not any(fnmatch.fnmatch(place, p) for p in patterns)) == []
    assert sorted(p for p in patterns if not any(fnmatch.fnmatch(place, p) for place in places)) == []


def test_a_candidate_that_changes_only_the_data_folder_migration_is_irreversible(repo: Path) -> None:
    candidate = _commit(repo, {"src/aiteam/data_dir_migration.py": "MOVED = True\n"})
    found = release_facts.facts(release_facts.Repo(repo), "v1.0.0", candidate)
    assert found["irreversible_paths"] == ["src/aiteam/data_dir_migration.py"]
    assert found["modules"]["irreversible"]


def test_commands_in_a_group_within_a_group_and_extras_installed_by_users_are_facts(repo: Path) -> None:
    """``aiteam thing deep on`` sits in a Typer app of thing_cmd itself; an optional extra other than dev is a
    runtime dependency, as the dependency triage counts it."""
    candidate = _commit(repo, {
        "src/aiteam/cli/commands/thing_cmd.py": THING_CMD + '\ndeep = typer.Typer()\napp.add_typer(deep, name="deep")\n'
                                                '\n@deep.command("on")\ndef on(): ...\n',
        "pyproject.toml": PYPROJECT + '\n[project.optional-dependencies]\ngraph = ["langgraph>=1.0"]\n'
                                     'dev = ["pytest>=8"]\n',
    })
    found = release_facts.facts(release_facts.Repo(repo), "v1.0.0", candidate)
    assert found["cli_commands"]["added"] == ["aiteam thing deep on"]
    assert found["dependencies"]["added"] == ["python langgraph: langgraph>=1.0"]


def _baseline(repo: Path, *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "release_baseline.py"), "--repo", str(repo), *argv],
                          capture_output=True, text=True, encoding="utf-8", check=False)


def _publish(repo: Path, version: str) -> None:
    git(repo, "tag", f"v{version}")
    advanced = _baseline(repo, "--advance", version)
    assert advanced.returncode == 0, advanced.stdout
    _commit(repo, {})


def test_a_baseline_left_behind_fails(repo: Path) -> None:
    result = _baseline(repo, "--previous", "v1.0.0")
    assert result.returncode == 1 and "没有推进" in result.stdout, result.stdout


def test_a_breaking_change_without_a_new_generation_fails(repo: Path) -> None:
    _publish(repo, "1.1.0")
    assert json.loads((repo / "scripts/released_generations.json").read_text())["api_contract"] == 1
    narrowed = {key: value for key, value in SHAPE.items() if not key.startswith("DELETE")}
    _commit(repo, {"scripts/api_contract.json": _contract(1, narrowed)})
    result = _baseline(repo, "--previous", "v1.1.0")
    assert result.returncode == 1 and "接口代号没抬" in result.stdout, result.stdout
    _commit(repo, {"scripts/api_contract.json": _contract(2, narrowed)})
    assert _baseline(repo, "--previous", "v1.1.0").returncode == 0


def test_additions_keep_the_generation(repo: Path) -> None:
    _publish(repo, "1.1.0")
    _commit(repo, {"scripts/api_contract.json": _contract(1, {**SHAPE, "GET /api/more": {}})})
    result = _baseline(repo, "--previous", "v1.1.0")
    assert result.returncode == 0, result.stdout


def test_no_published_generation_yet_is_a_fact(repo: Path) -> None:
    _commit(repo, {"scripts/released_generations.json": json.dumps(
        {"released_version": "1.0.0", "api_contract": None, "schema_generation": None})})
    result = _baseline(repo, "--previous", "v1.0.0")
    assert result.returncode == 0 and "第一份" in result.stdout, result.stdout

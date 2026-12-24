"""The checks that read Codex's calls to the service: the shipped registration (I15), and an installed one."""

from __future__ import annotations

import copy
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

from aiteam.mcp import codex_hooks

ROOT = Path(__file__).resolve().parents[2]
SHIPPED = json.loads((ROOT / "plugin/harness/codex/hooks.json").read_text(encoding="utf-8"))


def _module(name: str, path: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # a dataclass looks its module up while it is made
    spec.loader.exec_module(module)
    return module


check = _module("_codex_hook_surface_under_test", "scripts/check_codex_hook_surface.py")
installed = _module("_codex_installed_hooks_under_test", "scripts/check_codex_installed_hooks.py")
surface = _module("_codex_surface_under_test", "plugin/harness/codex/surface.py")


def _errors(manifest: dict) -> list[str]:
    errors: list[str] = []
    check.check_calls(surface, codex_hooks, manifest, errors)
    return errors


def test_the_shipped_registration_has_nothing_to_report() -> None:
    assert _errors(SHIPPED) == []


@pytest.mark.parametrize(("change", "said"), [
    (lambda call: call["input"].pop("session_id"), "参数不等于服务端读的字段表"),
    (lambda call: call["input"].update(session_id="${turn_id}"), "参数不等于服务端读的字段表"),
    (lambda call: call["input"].update(extra="x"), "多送了服务端不读的参数"),
    (lambda call: call.update(tool="os_hook"), "服务器与工具名应为"),
    (lambda call: call.update(server="other"), "服务器与工具名应为"),
    (lambda call: call.update(timeout=99), "timeout 应为"),
    *((lambda call, name=name: call.update({name: 1}), "多写了")
      for name in ("additionalContextLimit", "onFailure", "statusMessage", "includeWorkspaceRoots")),
], ids=["field-missing", "field-of-another-name", "field-not-read", "tool", "server", "limit", "context-limit",
        "on-failure", "status-message", "workspace-roots"])
def test_a_call_the_service_or_an_older_codex_would_take_differently_is_red(change, said: str) -> None:
    manifest = copy.deepcopy(SHIPPED)
    change(manifest["hooks"]["Stop"][0]["hooks"][0])
    assert [said in error for error in _errors(manifest)] == [True]


def test_an_event_without_its_call_or_with_a_second_process_is_red() -> None:
    manifest = copy.deepcopy(SHIPPED)
    commands = surface.render_manifest()["hooks"]
    manifest["hooks"]["Stop"] = commands["Stop"]
    first, second = _errors(manifest)
    assert "走 mcp_tool 的事件应恰为" in first and "还起进程的应只有" in second
    del manifest["hooks"]["Stop"]
    assert ["走 mcp_tool 的事件应恰为" in error for error in _errors(manifest)] == [True]


# --------------------------------------------------------------------------- an installation


@pytest.fixture
def strict(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    """Install the real adapter's files, register ``document``, and answer the strict check of it."""
    import subprocess

    home = tmp_path / "codex"
    home.mkdir()
    subprocess.run([sys.executable, str(ROOT / "scripts/codex_adapter.py"), "install", "--hooks-only",
                    "--codex-home", str(home)], check=True, capture_output=True, timeout=60)
    path = home / "hooks.json"

    def run(change=lambda _hooks: None) -> tuple[int, str]:
        document = json.loads(path.read_text(encoding="utf-8"))
        change(document["hooks"])
        path.write_text(json.dumps(document), encoding="utf-8")
        code = installed.main(["--strict", "--codex-home", str(home), "--repo-root", str(ROOT)])
        return code, capsys.readouterr().out

    return run


def _switch(hooks: dict) -> None:
    for event in codex_hooks.EVENTS:
        hooks[event] = [{"hooks": [codex_hooks.handler(event)]}]
    hooks["SessionStart"][0]["hooks"] = hooks["SessionStart"][0]["hooks"][:1]


def test_both_forms_of_the_registration_are_a_whole_installation(strict) -> None:
    code, out = strict()
    assert code == 0, out
    code, out = strict(_switch)
    assert code == 0, out
    assert installed.REG_REPLACED in out, "the scripts stay for sessions that were open before the update"


@pytest.mark.parametrize("change", [
    lambda hooks: hooks.pop("Stop"),
    lambda hooks: hooks["Stop"][0]["hooks"][0]["input"].pop("session_id"),
    lambda hooks: hooks["Stop"][0]["hooks"][0].update(tool="other"),
    lambda hooks: hooks.pop("SessionStart"),
], ids=["no-call", "field-missing", "other-tool", "no-process"])
def test_an_incomplete_one_is_not(strict, change) -> None:
    def broken(hooks: dict) -> None:
        _switch(hooks)
        change(hooks)

    code, out = strict(broken)
    assert code == 1 and "缺少预期的 Codex observer Hook 注册" in out

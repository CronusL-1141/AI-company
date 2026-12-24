"""The Codex hooks change from a process each to calls of the service: what the installer does to hooks.json.

Codex keeps the user's approval of a hook by its position in the file, so nothing of anybody else may
move, and only the positions a release names may ask again. The old side is the command form this
release still installs where Codex cannot call the service (v1.19.0 registered the same, I17b); going
back to v1.19.0 is done with its own installer.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import shlex
import subprocess
import sys
import time
import tomllib
from contextlib import nullcontext
from pathlib import Path

import pytest

from aiteam.mcp import codex_hooks
from aiteam.runtime import registry
from aiteam.services import codex_hook_readiness as readiness
from aiteam.services.notices.detectors import codex_trust
from aiteam.types import RuntimeProvider, RuntimeStatus
from tests.integration.install_box import archive
from unit.codex_registration_fixture import NEW_SERVICE, OLD_SERVICE, codex_sessions, handlers, service

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the source installation of Codex requires POSIX")

ROOT = Path(__file__).resolve().parents[2]
CODEX = ROOT / "plugin/harness/codex"
PYTHON = Path(sys.executable)
RETRUST = set(json.loads((CODEX / "hook-trust.baseline.lock").read_text(encoding="utf-8"))["retrust"])
RELEASE = "v1.19.0"


class Installer:
    """scripts/codex_adapter.py on one throwaway Codex home."""

    def __init__(self, home: Path) -> None:
        spec = importlib.util.spec_from_file_location("codex_adapter_calls", ROOT / "scripts/codex_adapter.py")
        self.rules = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.rules)
        self.home, self.manifest = home, home / "hooks.json"
        self.scripts = home / "hooks" / self.rules.OBSERVER_DIRNAME

    @property
    def document(self) -> dict:
        return json.loads(self.manifest.read_text(encoding="utf-8"))

    def write(self, document: dict) -> None:
        self.manifest.write_text(json.dumps(document, ensure_ascii=False, indent=4), encoding="utf-8")

    def commands(self) -> dict:
        """Install the command form: a process per event."""
        self.rules.install(ROOT, self.home, PYTHON, dry_run=False, hooks_only=True)
        assert not self.called()
        return self.document

    def update(self) -> None:
        self.rules.install(ROOT, self.home, PYTHON, dry_run=False)

    def uninstall(self) -> None:
        self.rules.uninstall(ROOT, self.home, PYTHON, dry_run=False)

    def ours(self) -> dict[tuple[str, int, int], dict]:
        return {place: handler for place, handler in handlers(self.document).items() if self.is_ours(handler)}

    def is_ours(self, handler: dict) -> bool:
        return codex_hooks.owns(handler) or str(self.scripts) in handler.get("command", "")

    def called(self) -> list[str]:
        return sorted(event for (event, _group, _index), handler in self.ours().items() if codex_hooks.owns(handler))


@pytest.fixture
def codex(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Installer:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    home = tmp_path / "home/.codex"
    home.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.delenv("CODEX_SQLITE_HOME", raising=False)
    monkeypatch.setenv("AITEAM_API_URL", "http://127.0.0.1:9")  # nothing answers there
    return Installer(home)


# --------------------------------------------------------------------------- somebody else's hooks


def _theirs(event: str, name: str) -> dict:
    return {"type": "command", "timeout": 7, "command": f"/custom/{name}.sh {event}", "statusMessage": "检查中"}


def _group(event: str, name: str) -> dict:
    return {"matcher": "Bash", "hooks": [_theirs(event, name)]}


ARRANGEMENTS = {
    "groups-ahead": lambda event, groups: groups.insert(0, _group(event, "ahead")),
    "groups-behind": lambda event, groups: groups.append(_group(event, "behind")),
    "groups-around": lambda event, groups: (groups.insert(0, _group(event, "ahead")), groups.append({"hooks": []}),
                                            groups.append(_group(event, "behind"))),
    "ahead-in-our-group": lambda event, groups: groups[0]["hooks"].insert(0, _theirs(event, "ahead")),
    "between-our-two": lambda event, groups: groups[0]["hooks"].insert(1, _theirs(event, "between")),
    "behind-in-our-group": lambda event, groups: groups[0]["hooks"].append(_theirs(event, "behind")),
}
# One of theirs behind one of ours in the same group: ours cannot leave without moving it.
HELD = {"between-our-two", "behind-in-our-group"}


def _of_others(codex: Installer) -> dict:
    """Their handlers by position, as they are spelled in the file, with the matcher of their group."""
    document = codex.document
    return {(event, group, index): (json.dumps(handler, ensure_ascii=False),
                                    document["hooks"][event][group].get("matcher"))
            for (event, group, index), handler in handlers(document).items() if not codex.is_ours(handler)}


@pytest.mark.parametrize("arrangement", ARRANGEMENTS)
def test_nothing_of_anybody_else_moves_or_changes(codex: Installer, arrangement: str) -> None:
    document = codex.commands()
    for event, groups in document["hooks"].items():
        ARRANGEMENTS[arrangement](event, groups)
    codex.write(document)
    theirs = _of_others(codex)
    assert {event for event, _group, _index in theirs} == set(document["hooks"])

    codex.update()
    assert _of_others(codex) == theirs
    assert codex.called() == sorted(codex_hooks.EVENTS), "one call an event"
    beside = sorted((event, Path(codex.rules._command_files(handler)[0]).name)
                    for (event, _group, _index), handler in codex.ours().items() if not codex_hooks.owns(handler))
    telemetry = [("SessionStart", "send_event_codex.py"), ("SubagentStart", "send_event_codex.py")]
    assert beside == sorted([("SessionStart", "session_bootstrap_codex.py"),
                             *(telemetry if arrangement == "behind-in-our-group" else [])])
    updated = codex.manifest.read_bytes()
    codex.update()
    assert codex.manifest.read_bytes() == updated, "a second update has nothing to change"

    if arrangement in HELD:
        with pytest.raises(RuntimeError, match="无法安全卸载中间 handler"):
            codex.uninstall()
        assert codex.manifest.read_bytes() == updated
        return
    codex.uninstall()
    assert not codex.ours() and _of_others(codex) == theirs
    codex.update()
    assert codex.called() == sorted(codex_hooks.EVENTS) and _of_others(codex) == theirs


def test_what_the_user_set_on_our_handlers_moves_into_the_call(codex: Installer) -> None:
    document = codex.commands()
    prompt = document["hooks"]["UserPromptSubmit"][0]["hooks"][0]
    prompt["command"] = prompt["command"].replace("leader-codex", "my-inbox my-project")
    prompt["timeout"] = 21
    document["hooks"]["PreToolUse"][0]["matcher"] = "Bash|apply_patch"
    codex.write(document)
    codex.update()
    now = handlers(codex.document)
    assert now["UserPromptSubmit", 0, 0] == {
        **codex_hooks.handler("UserPromptSubmit", reader="my-inbox", project_id="my-project"), "timeout": 21}
    assert codex.document["hooks"]["PreToolUse"][0] == {
        "matcher": "Bash|apply_patch", "hooks": [codex_hooks.handler("PreToolUse")]}


def test_a_later_release_gives_a_call_its_fields_and_keeps_the_users_own(codex: Installer) -> None:
    codex.update()
    document = codex.document
    chosen = {codex_hooks.READER: "my-inbox", codex_hooks.PROJECT: "my-project"}
    call = document["hooks"]["UserPromptSubmit"][0]["hooks"][0]
    call.update(timeout=21, input={"session_id": "${session_id}", **chosen})
    codex.write(document)
    codex.update()
    assert handlers(codex.document)["UserPromptSubmit", 0, 0] == {
        **codex_hooks.handler("UserPromptSubmit", **chosen), "timeout": 21}


# --------------------------------------------------------------------------- the user's approval


def _approvals(codex: Installer) -> dict[str, str]:
    """What Codex would write to config.toml if the user approved every OS hook of the file."""
    document = codex.document
    return {f"{codex.manifest}:{codex_trust._EVENTS[event]}:{group}:{index}":
            codex_trust.trusted_hash(event, document["hooks"][event][group], handler)
            for (event, group, index), handler in codex.ours().items()}


def _approve(codex: Installer, approvals: dict[str, str]) -> dict:
    lines = [f"[hooks.state.{json.dumps(key)}]\ntrusted_hash = {json.dumps(value)}\n" for key, value in
             approvals.items()]
    config = codex.home / "config.toml"
    text = config.read_text(encoding="utf-8") if config.exists() else ""
    config.write_text(text + "\n" + "\n".join(lines), encoding="utf-8")
    return tomllib.loads(config.read_text(encoding="utf-8"))


def test_exactly_the_named_positions_ask_for_approval_again(codex: Installer) -> None:
    codex.commands()
    start = json.dumps(handlers(codex.document)["SessionStart", 0, 0])
    before = _approvals(codex)
    config = _approve(codex, before)
    assert codex_trust._trust_state(codex.home, config, codex.document) == "trusted"
    codex.update()
    after = _approvals(codex)
    prefix = f"{codex.manifest}:"
    assert {key.removeprefix(prefix) for key in after if after[key] != before[key]} == RETRUST
    assert {key.removeprefix(prefix) for key in before.keys() - after.keys()} == {
        "session_start:0:1", "subagent_start:0:1"}
    assert len(RETRUST) == 6 and after.keys() < before.keys()
    assert json.dumps(handlers(codex.document)["SessionStart", 0, 0]) == start, "a session's start is as it was"
    # Updated and not approved yet: the detector says so, and only the start's script still runs.
    config = tomllib.loads((codex.home / "config.toml").read_text(encoding="utf-8"))
    assert codex_trust._trust_state(codex.home, config, codex.document) == "untrusted"
    [script] = codex_trust.trusted_adapter_hooks(codex.home, config)
    assert script.path.name == "session_bootstrap_codex.py"
    # Approved: Codex writes the new values over the old ones.
    approved = {**config, "hooks": {"state": {key: {"trusted_hash": value} for key, value in after.items()}}}
    assert codex_trust._trust_state(codex.home, approved, codex.document) == "trusted"


# --------------------------------------------------------------------------- versions side by side


def test_a_session_open_since_before_the_update_still_runs_its_commands(codex: Installer) -> None:
    before = codex.commands()
    codex.update()
    env = {**os.environ, "XDG_STATE_HOME": str(codex.home / "state")}
    for (event, _group, _index), handler in handlers(before).items():
        payload = {"hook_event_name": event, "session_id": "open", "cwd": str(codex.home), "tool_name": "update_plan"}
        ran = subprocess.run(["/bin/sh", "-c", handler["command"]], input=json.dumps(payload), env=env,
                             capture_output=True, text=True, timeout=30)
        assert ran.returncode == 0 and "Traceback" not in ran.stderr, ran.stderr


def test_a_service_of_before_the_update_keeps_the_registration_until_it_is_restarted(
        codex: Installer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    codex.commands()
    before = codex.manifest.read_bytes()
    lines = readiness.explain(readiness.Blocker(readiness.OLD_SERVICE), minimum="", tool="")
    assert "请先重启 AI Team OS 服务" in lines[0]
    with service(OLD_SERVICE) as url:
        monkeypatch.setenv("AITEAM_API_URL", url)
        codex.update()
        assert codex.manifest.read_bytes() == before
        said = capsys.readouterr().out
        assert all(line in said for line in lines)
        assert codex.rules.main(["status", "--hooks-only", "--codex-home", str(codex.home)]) == 0
        assert lines[0] in capsys.readouterr().out
        config = (codex.home / "config.toml").read_bytes()
    with service(NEW_SERVICE) as url:
        # Restarted at another address here; the user's own config names where it is.
        (codex.home / "config.toml").write_bytes(config.replace(
            tomllib.loads(config.decode())["mcp_servers"]["ai-team-os"]["url"].encode(), f"{url}/mcp/".encode()))
        merged, kept = codex.rules.plan_registration(
            ROOT, codex.home, PYTHON, codex.document, {"url": f"{url}/mcp/"})
    assert kept == () and handlers(merged)["Stop", 0, 0] == codex_hooks.handler("Stop")


def _registers(source: RuntimeProvider) -> None:
    """The installation that starts the service of this machine's data from now on."""
    (Path.home() / ".aiteam").mkdir(exist_ok=True)
    registry.save(registry.selected_db(), RuntimeStatus(ok=True, state="stopped", provider=source))


def _provides_the_service(checkout: Path, python: Path = PYTHON) -> None:
    _registers(RuntimeProvider(kind="source", code_root=str(checkout / "src"), python=str(python)))


@pytest.mark.parametrize("answer", [None, OLD_SERVICE, NEW_SERVICE], ids=["not-running", "running-old", "running-new"])
def test_an_older_installation_that_starts_the_service_next_keeps_the_commands(
        codex: Installer, released: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture,
        answer: dict | None) -> None:
    codex.commands()
    before = codex.manifest.read_bytes()
    _provides_the_service(released)
    command = shlex.join(["aiteam", "service", "restart", "--source-root", str(ROOT)])
    lines = readiness.explain(readiness.Blocker(readiness.OTHER_INSTALLATION, detail=command), minimum="", tool="")
    with service(answer) if answer else nullcontext(os.environ["AITEAM_API_URL"]) as url:
        monkeypatch.setenv("AITEAM_API_URL", url)
        codex.update()
    assert codex.manifest.read_bytes() == before
    said = capsys.readouterr().out
    assert command in lines[0] and all(line in said for line in lines)
    _provides_the_service(ROOT)  # what the command does
    codex.update()
    assert codex.called() == sorted(codex_hooks.EVENTS)


def test_a_checkout_does_not_take_over_from_the_desktop_app_by_the_command_that_refuses_it(
        codex: Installer, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    """A service the app keeps running at login is given up through the app only."""
    version = tmp_path / "program/versions/before"
    python, code = version / "python/bin/python3.12", version / "python/lib"
    for path in (python, version / "build.json", *(code / "aiteam" / name for name in (
            "__init__.py", "api/app.py", "runtime/serve.py"))):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(0o755)
    _registers(RuntimeProvider(kind="desktop", code_root=str(code), python=str(python)))
    codex.update()
    said = capsys.readouterr().out
    app = tmp_path.resolve() / "program/aiteam-app"  # not on PATH by itself
    assert shlex.join([str(app), "desktop", "switch", "--to", "source", "--root", str(ROOT)]) in said
    assert "service restart" not in said and not codex.called()


def _cannot_start(tmp_path: Path, _monkeypatch: pytest.MonkeyPatch) -> str:
    _provides_the_service(ROOT, python=tmp_path / "no-python")
    return "无法用"


def _lacks_the_dependencies(_tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setitem(sys.modules, "aiteam.runtime.registry", None)
    return "aiteam.runtime.registry"


@pytest.mark.parametrize("prepare", [_cannot_start, _lacks_the_dependencies])
def test_where_it_cannot_be_told_which_installation_starts_next_the_commands_stay(
        codex: Installer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture,
        prepare) -> None:
    reason = prepare(tmp_path, monkeypatch)
    codex.update()
    assert not codex.called() and len(codex.ours()) == 9
    [line] = [line for line in capsys.readouterr().out.splitlines() if "定不下来下次由哪份安装" in line]
    assert reason in line


@pytest.mark.parametrize("registered", ["none", "itself", "gone"])
def test_the_calls_are_registered_where_this_installation_starts_the_service_next(
        codex: Installer, tmp_path: Path, registered: str) -> None:
    (Path.home() / ".aiteam").mkdir()
    if registered != "none":
        _provides_the_service(ROOT if registered == "itself" else tmp_path / "gone")
    codex.update()
    assert codex.called() == sorted(codex_hooks.EVENTS)


def _old_only(codex: Installer) -> None:
    codex_sessions(codex.home, ("0.147.0", time.time() - 86400))


def _in_turns(codex: Installer) -> None:
    now = time.time()
    codex_sessions(codex.home, ("0.180.0", now - 3 * 86400), ("0.147.0", now - 2 * 86400), ("0.180.0", now - 86400))


def _unreadable(codex: Installer) -> None:
    (codex.home / "state_5.sqlite").write_bytes(b"not a database")


def _user_lists(line: str):
    def write(codex: Installer) -> None:
        config = codex.home / "config.toml"
        config.write_text(f'[mcp_servers.ai-team-os]\nurl = "{os.environ["AITEAM_API_URL"]}/mcp/"\n{line}\n',
                          encoding="utf-8")
    return write


@pytest.mark.parametrize("prepare, hooks_only, says", [
    (_old_only, False, ("检测到 Codex 0.147.0，OS 的 hook 需要 0.149.0 或更高", "Found Codex 0.147.0")),
    (_in_turns, False, ("0.180.0 和 0.147.0，0.147.0 最后一次开会话是", "0.180.0 and 0.147.0")),
    (_unreadable, False, ("读不出 Codex 的会话记录", "record of sessions")),
    (None, True, ("没有通过 HTTP 接上本机 OS 的 MCP", "over HTTP")),
    (_user_lists(""), True, ("加上 --no-hooks-only 再更新一次", "once more with --no-hooks-only")),
    (_user_lists('enabled_tools = ["task_list_project"]'), False, ("设了 enabled_tools", "sets enabled_tools")),
    (_user_lists('disabled_tools = ["os_hook_event"]'), False, ("设了 disabled_tools", "sets disabled_tools")),
], ids=["codex-too-old", "two-codex-in-turns", "sessions-unreadable", "hooks-only", "connection-kept", "enabled-tools",
        "disabled-tools"])
@pytest.mark.parametrize("installed", [False, True], ids=["new-install", "update"])
def test_where_codex_cannot_call_the_service_the_commands_stay(
        codex: Installer, capsys: pytest.CaptureFixture, prepare, hooks_only: bool, says, installed: bool) -> None:
    before = codex.commands() if installed else None
    if prepare:
        prepare(codex)
    user_config = codex.home / "config.toml"
    settings = tomllib.loads(user_config.read_text(encoding="utf-8")) if user_config.exists() else {}
    capsys.readouterr()
    codex.rules.install(ROOT, codex.home, PYTHON, dry_run=False, hooks_only=hooks_only)
    out = capsys.readouterr().out
    assert all(line in out for line in says)
    assert not codex.called() and len(codex.ours()) == 9
    if installed:
        assert codex.document == before
    if user_config.exists():  # the user's own lists are not touched
        now = tomllib.loads(user_config.read_text(encoding="utf-8"))["mcp_servers"]["ai-team-os"]
        for key in ("enabled_tools", "disabled_tools"):
            assert now.get(key) == settings.get("mcp_servers", {}).get("ai-team-os", {}).get(key)


def test_hooks_alone_keep_the_commands_until_the_connection_is_taken_over_too(
        codex: Installer, capsys: pytest.CaptureFixture) -> None:
    """The connection that is kept may lead to a service of another installation, one that cannot be called."""
    def run(command: str, *mode: str) -> str:
        assert codex.rules.main([command, *mode, "--codex-home", str(codex.home)]) == 0
        return capsys.readouterr().out

    _user_lists("")(codex)
    run("install", "--hooks-only")
    for command in ("status", "update"):  # neither says there is something to repair
        assert "--no-hooks-only" in run(command) and not codex.called()
    run("update", "--no-hooks-only")
    assert codex.called() == sorted(codex_hooks.EVENTS)


def test_a_call_registered_already_stays_whatever_answers_now(codex: Installer) -> None:
    """The commands beside it would record everything twice; asking again would only cost an approval."""
    codex.update()
    registered = codex.manifest.read_bytes()
    _old_only(codex)
    codex.update()
    assert codex.manifest.read_bytes() == registered


def test_a_call_that_cannot_be_brought_up_to_date_gets_no_commands_beside_it(
        codex: Installer, capsys: pytest.CaptureFixture) -> None:
    """The second command of a session's start would ask for one more approval, and go again with the next update."""
    codex.update()
    document = codex.document
    del document["hooks"]["PreToolUse"][0]["hooks"][0]["input"]["model"]  # what an earlier release sent
    codex.write(document)
    registered = codex.manifest.read_bytes()
    _old_only(codex)
    capsys.readouterr()
    codex.update()
    assert "检测到 Codex 0.147.0" in capsys.readouterr().out
    assert codex.manifest.read_bytes() == registered
    # An event with nothing of OS left is recorded again, in the form every version reads.
    del document["hooks"]["Stop"]
    codex.write(document)
    codex.update()
    now = handlers(codex.document)
    assert "send_event_codex.py" in now.pop(("Stop", 0, 0))["command"] and now == handlers(document)


# --------------------------------------------------------------------------- back to the release before


@pytest.fixture(scope="module")
def released(tmp_path_factory: pytest.TempPathFactory) -> Path:
    known = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--verify", f"refs/tags/{RELEASE}"],
                           capture_output=True)
    if known.returncode:
        pytest.skip(f"needs the {RELEASE} tag")
    return archive(RELEASE, tmp_path_factory.mktemp("released") / "source", "pyproject.toml", "scripts",
                   "src/aiteam", "plugin/harness/codex")


def _released_installer(released: Path, codex: Installer) -> None:
    ran = subprocess.run([sys.executable, "-B", str(released / "scripts/codex_adapter.py"), "install",
                          "--codex-home", str(codex.home)], capture_output=True, text=True, timeout=60)
    assert ran.returncode == 0, ran.stderr


@pytest.mark.parametrize("ahead", [False, True], ids=["alone", "behind-somebody-else"])
def test_going_back_leaves_the_registration_the_old_release_installs(
        codex: Installer, released: Path, ahead: bool) -> None:
    if ahead:
        codex.write({"hooks": {event: [_group(event, "ahead")] for event in ("PreToolUse", "SessionStart", "Stop")}})
    _released_installer(released, codex)
    never_updated, approvals = codex.manifest.read_bytes(), _approvals(codex)
    assert len(codex.ours()) == 9
    codex.update()
    assert codex.called() == sorted(codex_hooks.EVENTS)
    codex.uninstall()
    _released_installer(released, codex)
    assert codex.manifest.read_bytes() == never_updated
    assert _approvals(codex) == approvals


def test_going_back_with_somebody_elses_groups_behind_leaves_them_in_place(codex: Installer, released: Path) -> None:
    _released_installer(released, codex)
    document = codex.document
    document["hooks"]["Stop"].append(_group("Stop", "behind"))
    codex.write(document)
    codex.update()
    codex.uninstall()
    _released_installer(released, codex)
    stop = codex.document["hooks"]["Stop"]
    assert stop[0] == {"hooks": []} and stop[1] == _group("Stop", "behind")
    assert stop[2:] == document["hooks"]["Stop"][:1]


@pytest.mark.parametrize("remedy", ["uninstall", "update"])
def test_the_old_release_on_top_of_the_new_one_registers_both_until_the_new_one_clears_it(
        codex: Installer, released: Path, remedy: str) -> None:
    codex.update()
    _released_installer(released, codex)
    both = codex.ours()
    assert codex.called() == sorted(codex_hooks.EVENTS) and len(both) == 6 + 9
    getattr(codex, remedy)()
    if remedy == "uninstall":
        assert not codex.ours()
    else:
        assert codex.called() == sorted(codex_hooks.EVENTS) and len(codex.ours()) == 7


# --------------------------------------------------------------------------- a failure half way


@pytest.mark.parametrize("failing", ["hooks.json", "config.toml", ".aiteam-codex-install.json"])
def test_an_update_that_fails_half_way_leaves_every_file_byte_for_byte(
        codex: Installer, monkeypatch: pytest.MonkeyPatch, failing: str) -> None:
    document = codex.commands()
    document["hooks"]["Stop"].append(_group("Stop", "behind"))
    codex.write(document)  # the user's own layout of the file
    before = {path: path.read_bytes() for path in codex.home.rglob("*") if path.is_file()}
    write, written = codex.rules._managed.write_bytes, []

    def fail_once(root, path, content, *, mode=None):
        if path.name == failing and failing not in written:
            written.append(failing)
            raise OSError("injected failure")
        write(root, path, content, mode=mode)
        written.append(path.name)

    monkeypatch.setattr(codex.rules._managed, "write_bytes", fail_once)
    with pytest.raises(OSError, match="injected failure"):
        codex.update()
    if failing == "config.toml":  # the last one written
        assert written.count("hooks.json") == 2, "changed, and put back"
    now = {path: path.read_bytes() for path in codex.home.rglob("*") if path.is_file() and ".bak-" not in path.name}
    assert now == before


def test_the_manual_way_out_for_a_linked_file_is_the_whole_of_each_changed_event(
        codex: Installer, tmp_path: Path) -> None:
    document = codex.commands()
    document["hooks"]["Stop"].append(_group("Stop", "behind"))
    dotfiles = tmp_path / "dotfiles.json"
    dotfiles.write_text(json.dumps(document), encoding="utf-8")
    codex.manifest.unlink()
    codex.manifest.symlink_to(dotfiles)
    with pytest.raises(RuntimeError) as refused:
        codex.update()
    message = str(refused.value)
    by_hand = json.loads(message[message.index("{"):])["hooks"]
    expected = copy.deepcopy(document)
    expected["hooks"].update(by_hand)
    dotfiles.write_text(json.dumps(expected), encoding="utf-8")
    assert by_hand["Stop"][1] == _group("Stop", "behind")
    codex.update()  # what it asked for is what it wants: nothing to write to the link
    assert codex.called() == sorted(codex_hooks.EVENTS)

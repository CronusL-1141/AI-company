"""The desktop program, Codex calling the service itself, and going back to a release that cannot be called.

A program that replaces itself changes the registration while the old service still runs, and puts it
back when the new release does not start. Codex keeps the user's approval by position and content, so
putting it back has to be exact.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest
from unit.codex_registration_fixture import NEW_SERVICE, OLD_SERVICE, codex_sessions, handlers, service
from unit.desktop import codex_program
from unit.desktop.codex_program import apply, hooks
from unit.desktop.test_maintenance import _cli
from unit.desktop.test_maintenance import program as program

from aiteam.desktop import adapters, codex_registration, layout, program_state, resources
from aiteam.desktop.adapter_state import read_state
from aiteam.desktop.codex_adapter import execute, unswitched
from aiteam.mcp import codex_hooks
from aiteam.runtime import provider, registry
from aiteam.services.notices.detectors import codex_trust
from aiteam.types import (
    AdapterOperation,
    AdapterTarget,
    DesktopOperation,
    DesktopRollback,
    DesktopSelection,
    RuntimeProvider,
    RuntimeStatus,
)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Codex reaches OS over HTTP on POSIX only")

RELEASE = "v1.19.0"
THEIRS = {"matcher": "Bash", "hooks": [{"type": "command", "command": "/custom/guard.sh", "timeout": 7}]}


@pytest.fixture(scope="module")
def released(tmp_path_factory: pytest.TempPathFactory) -> Path:
    from tests.integration.install_box import ROOT, archive

    if subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--verify", f"refs/tags/{RELEASE}"],
                      capture_output=True).returncode:
        pytest.skip(f"needs the {RELEASE} tag")
    return archive(RELEASE, tmp_path_factory.mktemp("released") / "source", "pyproject.toml", "scripts", "src",
                   "plugin/harness/codex")


@pytest.fixture
def new(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AdapterTarget:
    """This release, selected; its service answers Codex's calls."""
    return codex_program.installed(tmp_path, monkeypatch)


@pytest.fixture
def old(new: AdapterTarget, released: Path) -> AdapterTarget:
    """The release before the calls in the same program, selected."""
    version = codex_program.add_version(new.program_root, "before", released)
    _select(new, "before")
    return new.model_copy(update={"version_dir": version})


def _select(target: AdapterTarget, build: str) -> None:
    (target.program_root / "CURRENT").write_text(f"{build}\n", encoding="ascii")


def _file(target: AdapterTarget) -> bytes:
    return (target.root / "hooks.json").read_bytes()


def _write(target: AdapterTarget, document: dict) -> None:
    """The way a user's editor lays it out."""
    (target.root / "hooks.json").write_text(json.dumps(document, ensure_ascii=False, indent=4), encoding="utf-8")


def _called(target: AdapterTarget) -> set[str]:
    return {event for (event, _group, _index), handler in handlers(hooks(target)).items() if codex_hooks.owns(handler)}


def _approve(target: AdapterTarget) -> dict[str, dict]:
    """The state Codex writes when the user approves everything registered now."""
    document = hooks(target)
    return {f"{target.root / 'hooks.json'}:{codex_trust._EVENTS[event]}:{group}:{index}":
            {"trusted_hash": codex_trust.trusted_hash(event, document["hooks"][event][group], handler)}
            for (event, group, index), handler in handlers(document).items()}


def _asks_again(target: AdapterTarget, approved: dict[str, dict]) -> set[str]:
    prefix = f"{target.root / 'hooks.json'}:"
    return {key.removeprefix(prefix) for key, value in _approve(target).items() if approved.get(key) != value}


def _said(target: AdapterTarget, operation: str) -> str:
    """What the user is told when the connection is made."""
    return apply(target, "connect", operation)[1]


# --------------------------------------------------------------------------- there and back


def test_an_undone_update_gives_back_the_file_and_the_approvals(new: AdapterTarget, old: AdapterTarget) -> None:
    _write(old, {"hooks": {"Stop": [THEIRS]}, "custom": "注释"})
    apply(old, "connect", "install")
    document = hooks(old)
    document["hooks"]["PreToolUse"].append(THEIRS)
    _write(old, document)
    before, approved = _file(old), _approve(old)
    assert not _called(old)

    apply(new, "connect", "update")
    assert _called(new) == set(codex_hooks.EVENTS)
    assert _asks_again(new, approved) == {"pre_tool_use:0:0", "post_tool_use:0:0", "user_prompt_submit:0:0",
                                          "subagent_start:0:0", "subagent_stop:0:0", "stop:1:0"}
    apply(old, "connect", "undone")
    assert _file(old) == before, "nobody else wrote to it since: the bytes of before the update"
    assert not _asks_again(old, approved)
    # What is kept of it is a record the program of that release can read.
    state = read_state(old)
    assert not any(codex_registration.concerns_calls(edit["registration"]) for edit in state["active"])
    assert execute(old, "status").ok
    apply(old, "disconnect", "leave")
    assert hooks(old) == {"hooks": {"Stop": [THEIRS], "PreToolUse": [{"matcher": "*", "hooks": []}, THEIRS]},
                          "custom": "注释"}


def test_several_releases_on_a_connection_are_taken_back_to_the_one_before_the_calls(
        new: AdapterTarget, old: AdapterTarget) -> None:
    apply(old, "connect", "install")
    before = _file(old)
    apply(new, "connect", "update")
    document = hooks(new)
    document["hooks"]["Stop"].append(THEIRS)
    _write(new, document)
    later = new.model_copy(update={"version_dir": codex_program.add_version(new.program_root, "later")})
    materials = later.version_dir / "materials" / codex_program.CALLS
    materials.write_text(materials.read_text(encoding="utf-8").replace('"permission_mode")', '"permission_mode", "x")'),
                         encoding="utf-8")
    apply(later, "connect", "next-update")
    assert handlers(hooks(later))["Stop", 0, 0]["input"]["x"] == "${x}"
    apply(old, "connect", "back")
    expected = json.loads(before)
    expected["hooks"]["Stop"].append(THEIRS)
    assert hooks(old) == expected
    apply(old, "disconnect", "leave")
    assert hooks(old) == {"hooks": {"Stop": [{"hooks": []}, THEIRS]}}


def _source_install(released: Path, target: AdapterTarget) -> None:
    """v1.19.0 from a checkout, by its own installer."""
    subprocess.run([sys.executable, "-B", str(released / "scripts/codex_adapter.py"), "install", "--codex-home",
                    str(target.root), "--api-url", target.api_url], check=True, capture_output=True, timeout=60)


@pytest.mark.parametrize("destination", ["checkout", "earlier-program"])
def test_a_checkout_taken_over_and_switched_at_once_can_be_gone_back_from(
        new: AdapterTarget, old: AdapterTarget, released: Path, destination: str) -> None:
    """One edit changed the commands to the program's and then to calls, and is taken back whole."""
    _source_install(released, new)
    before, approved = _file(new), _approve(new)
    _select(new, "one")
    apply(new, "connect", "take-over")
    assert _called(new) == set(codex_hooks.EVENTS)
    if destination == "checkout":
        back = new.model_copy(update={"source_root": released, "source_python": Path(sys.executable)})
        apply(back, "connect", "back")
        assert _file(back) == before and not _asks_again(back, approved)
    else:
        back = old
        apply(back, "connect", "back")
        commands = [handler["command"] for handler in handlers(hooks(back)).values()]
        assert len(commands) == 9 and all("aiteam-host" in command for command in commands)
    assert not _called(back) and execute(back, "status").ok
    apply(back, "disconnect", "leave")
    assert _file(back) == before


def _source_install_with_a_group_of_its_own(released: Path, target: AdapterTarget) -> None:
    """Where the user keeps the second command of a session's start in a group of its own, with a hook of
    theirs behind it. The calls make that command redundant."""
    _source_install(released, target)
    document = hooks(target)
    telemetry = document["hooks"]["SessionStart"][0]["hooks"].pop()
    assert "send_event_codex.py" in telemetry["command"]
    document["hooks"]["SessionStart"] += [{"hooks": [telemetry]}, THEIRS]
    _write(target, document)


def test_after_somebody_elses_edit_the_commands_return_to_their_places(
        new: AdapterTarget, old: AdapterTarget, released: Path) -> None:
    _source_install_with_a_group_of_its_own(released, old)
    apply(old, "connect", "install")
    before, approved = hooks(old)["hooks"], _approve(old)
    apply(new, "connect", "update")
    updated = hooks(new)
    assert updated["hooks"]["SessionStart"][1:] == [{"hooks": []}, THEIRS]
    updated["hooks"]["Stop"].append(THEIRS)
    _write(new, updated)
    apply(old, "connect", "undone")
    assert hooks(old)["hooks"] == {**before, "Stop": [*before["Stop"], THEIRS]}
    assert _asks_again(old, approved) == {"stop:1:0"}, "only what they added themselves"


def test_a_command_whose_place_is_gone_returns_to_the_end(new: AdapterTarget, released: Path) -> None:
    _source_install_with_a_group_of_its_own(released, new)
    source = hooks(new)["hooks"]["SessionStart"]
    apply(new, "connect", "switch-to-the-program")
    updated = hooks(new)
    assert updated["hooks"]["SessionStart"][1:] == [{"hooks": []}, THEIRS]
    del updated["hooks"]["SessionStart"][1]  # tidied away: theirs has the place now
    _write(new, updated)
    apply(new, "disconnect", "leave")
    start, telemetry, theirs = source
    assert hooks(new)["hooks"]["SessionStart"] == [start, theirs, telemetry]


def test_an_approval_of_the_calls_has_to_be_given_again_after_going_back(
        new: AdapterTarget, old: AdapterTarget) -> None:
    """Codex keeps one approval a position: the one for the call took the place of the one for the command."""
    apply(old, "connect", "install")
    approved = _approve(old)
    apply(new, "connect", "update")
    approved.update(_approve(new))
    assert not _asks_again(new, approved)
    apply(old, "connect", "undone")
    assert _asks_again(old, approved) == {"pre_tool_use:0:0", "post_tool_use:0:0", "user_prompt_submit:0:0",
                                          "subagent_start:0:0", "subagent_stop:0:0", "stop:0:0"}


def test_a_connection_that_is_undone_or_ended_gives_back_the_users_own_file(new: AdapterTarget) -> None:
    _write(new, {"hooks": {"Stop": [THEIRS]}})
    original = _file(new)
    for phase in ("prepare", "commit", "undo"):
        assert execute(new, "connect", phase, "first").ok
    assert _file(new) == original
    assert execute(new, "connect", "finish", "first").ok
    apply(new, "connect", "again")
    assert _called(new) == set(codex_hooks.EVENTS)
    apply(new, "disconnect", "leave")
    assert _file(new) == original


# --------------------------------------------------------------------------- the program of v1.19.0


_RUN = """
import sys
from aiteam.desktop.codex_adapter import execute
from aiteam.types import AdapterTarget
target = AdapterTarget.model_validate_json(sys.argv[1])
for phase in sys.argv[4:]:
    result = execute(target, sys.argv[2], phase, sys.argv[3])
    assert result.ok, (phase, result.reason, result.message)
"""


def _by_its_own_program(released: Path, target: AdapterTarget, action: str, *phases: str) -> None:
    ran = subprocess.run([sys.executable, "-B", "-c", _RUN, target.model_dump_json(), action, f"old-{action}",
                          *(phases or ("prepare", "commit", "finish"))],
                         env={**os.environ, "PYTHONPATH": str(released / "src")}, capture_output=True, text=True,
                         timeout=60)
    assert ran.returncode == 0, ran.stderr


def test_the_program_of_the_last_release_goes_on_from_an_undone_update(
        new: AdapterTarget, old: AdapterTarget, released: Path) -> None:
    _by_its_own_program(released, old, "connect")
    before, approved = _file(old), _approve(old)
    assert len(approved) == 9 and not _called(old)
    apply(new, "connect", "update")
    assert _called(new) == set(codex_hooks.EVENTS)
    apply(old, "connect", "undone")
    assert _file(old) == before and not _asks_again(old, approved)
    _by_its_own_program(released, old, "status", "preview")
    _by_its_own_program(released, old, "repair")
    assert _file(old) == before
    _by_its_own_program(released, old, "disconnect")
    assert hooks(old)["hooks"] == {}


def test_an_update_the_old_program_carries_out_itself_changes_the_registration_the_next_time(
        new: AdapterTarget, old: AdapterTarget, released: Path) -> None:
    _by_its_own_program(released, old, "connect")
    before = _file(old)
    _by_its_own_program(released, new, "repair")
    assert _file(new) == before
    _select(new, "one")
    apply(new, "repair", "by-the-new-program")
    assert _called(new) == set(codex_hooks.EVENTS)


# --------------------------------------------------------------------------- where it does not change


def test_the_running_service_decides_unless_it_is_being_replaced(new: AdapterTarget) -> None:
    """In a program change the service of the new release starts after the registration is written."""
    with service(OLD_SERVICE) as url:
        here = new.model_copy(update={"api_url": url})
        said = _said(here, "connect")
        assert not _called(here) and "请先重启 AI Team OS 服务" in said
        assert unswitched(here) and unswitched(here) in said
        first = _file(here)
        # The same service, about to give way to this one: previewed by another selection, then recorded.
        codex_program.add_version(here.program_root, "another")
        _select(here, "another")
        assert "Codex Hook 注册" in execute(here, "repair").changes
        _select(here, "one")
        change = _program_change(here)
        program_state.write(here.program_root, program_state.OPERATION, change)
        assert "Codex Hook 注册" in execute(here, "repair").changes
        # A change that leaves another installation's service running does not replace it.
        same = change.model_copy(update={"previous": change.previous.model_copy(update={"provider": change.target})})
        program_state.write(here.program_root, program_state.OPERATION, same)
        assert "Codex Hook 注册" not in execute(here, "repair").changes
        program_state.write(here.program_root, program_state.OPERATION, None)
        assert _file(here) == first
    apply(here, "repair", "service-stopped")
    assert _called(here) == set(codex_hooks.EVENTS) and not unswitched(here)


def _takes_over(target: AdapterTarget) -> str:
    """The command to type; the program's folder is not on PATH by itself."""
    return shlex.join([str(target.program_root / "aiteam-app"), "desktop", "switch", "--to", "package"])


def _connection(target: AdapterTarget) -> dict:
    return tomllib.loads((target.root / "config.toml").read_text(encoding="utf-8"))["mcp_servers"]["ai-team-os"]


def _provides_the_service(source: RuntimeProvider) -> None:
    registry.save(registry.selected_db(), RuntimeStatus(ok=True, state="stopped", provider=source))


def test_an_older_checkout_that_starts_the_service_keeps_the_commands_until_the_program_replaces_it(
        new: AdapterTarget, released: Path) -> None:
    _provides_the_service(RuntimeProvider(kind="source", code_root=str(released / "src"), python=sys.executable))
    assert _takes_over(new) in _said(new, "connect")
    assert not _called(new)
    codex_program.add_version(new.program_root, "another")
    _select(new, "another")  # replaced: this version is not the selected one
    assert "Codex Hook 注册" in execute(new, "repair").changes
    _select(new, "one")
    assert "Codex Hook 注册" not in execute(new, "repair").changes
    _provides_the_service(provider.current())
    apply(new, "repair", "switched")
    assert _called(new) == set(codex_hooks.EVENTS)


def test_the_data_the_program_was_installed_for_says_which_installation_starts_the_service(
        new: AdapterTarget, released: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The user kept an older folder; what this process would use by itself says nothing of it."""
    chosen = tmp_path / "chosen data/aiteam.db"
    chosen.parent.mkdir()
    codex_program.bind(new.program_root, chosen)
    with monkeypatch.context() as patch:
        patch.setenv("AITEAM_DB_PATH", str(chosen))
        _provides_the_service(RuntimeProvider(kind="source", code_root=str(released / "src"), python=sys.executable))
    assert _takes_over(new) in _said(new, "connect") and not _called(new)


def test_a_connection_that_stays_the_checkouts_keeps_the_commands(
        new: AdapterTarget, released: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its service has the data of the checkout, where another installation may start it; the program knows its own."""
    _source_install(released, new)
    server = _connection(new)
    _provides_the_service(RuntimeProvider(kind="source", code_root=str(released / "src"), python=sys.executable))
    chosen = tmp_path / "chosen data/aiteam.db"
    chosen.parent.mkdir()
    codex_program.bind(new.program_root, chosen)
    with monkeypatch.context() as patch:
        patch.setenv("AITEAM_DB_PATH", str(chosen))
        _provides_the_service(provider.current())
    hooks_alone = new.model_copy(update={"hooks_only": True})
    said = _said(hooks_alone, "hooks-alone")
    assert not _called(new) and _connection(new) == server
    assert unswitched(hooks_alone) in said and "没有动已有的 MCP 连接" in said
    apply(new, "connect", "all")
    assert _called(new) == set(codex_hooks.EVENTS) and _connection(new) != server


def test_a_checkout_that_takes_the_connection_over_from_an_earlier_program_is_called(
        new: AdapterTarget, old: AdapterTarget) -> None:
    apply(old, "connect", "connect")
    assert not _called(old)
    _select(new, "one")
    checkout = new.model_copy(update={"source_root": codex_program.ROOT, "source_python": Path(sys.executable)})
    apply(checkout, "connect", "back")
    assert _called(checkout) == set(codex_hooks.EVENTS) and not unswitched(checkout)
    assert "aiteam-host" not in _file(checkout).decode() + _connection(checkout)["http_headers_helper"]


def _program_change(target: AdapterTarget) -> DesktopOperation:
    def provider(build: str) -> RuntimeProvider:
        return RuntimeProvider(kind="desktop", build_id=build, python=sys.executable,
                               code_root=str(target.program_root / "versions" / build))

    return DesktopOperation(
        action="update", desired=DesktopSelection(build_id="one"), target=provider("one"),
        previous=DesktopRollback(program=DesktopSelection(build_id="before"), clock=0, provider=provider("before"),
                                 database=target.program_root / "os.db"),
        service=RuntimeStatus(ok=True, state="running", url=target.api_url),
        connections=AdapterOperation(operation="update", action="repair", targets=[target]))


def test_a_connection_beside_an_old_codex_keeps_the_commands_and_says_why(new: AdapterTarget) -> None:
    codex_sessions(new.root, ("0.147.0", time.time() - 86400))
    with service(NEW_SERVICE) as url:
        here = new.model_copy(update={"api_url": url})
        assert "检测到 Codex 0.147.0" in _said(here, "connect")
    assert not _called(here) and len(handlers(hooks(here))) == 9
    preview = execute(here, "repair")
    assert "Codex Hook 注册" not in preview.changes and "0.147.0" not in preview.message + "".join(preview.kept)


def test_a_file_with_calls_from_elsewhere_is_named_by_a_release_that_cannot_answer(
        new: AdapterTarget, old: AdapterTarget) -> None:
    _write(old, {"hooks": {"Stop": [{"hooks": [codex_hooks.handler("Stop")]}]}})
    result = execute(old, "connect")
    assert result.ok and any("mcp_tool" in line for line in result.kept)


# --------------------------------------------------------------------------- an update of the whole program


@pytest.fixture
def connected(program, sandbox: Path, released: Path) -> list[AdapterTarget]:
    """Two Codex homes on the release before the calls, and the update that has them."""
    for version, tree in ((program.first, released), (program.next, codex_program.ROOT)):
        codex_program.add_materials(version, tree)
        (version / "resources.json").write_text(json.dumps(resources.inventory(version)))
    homes = [sandbox / "codex one", sandbox / "codex two"]
    for home in homes:
        home.mkdir()
    adapters.change([adapters.select("codex", home) for home in homes], "connect")
    assert layout.selected_version(program.root) == program.first
    return adapters.registered(program.root)


def test_the_whole_update_says_once_why_codex_still_starts_processes(
        program, connected: list[AdapterTarget]) -> None:
    for target in connected:
        codex_sessions(target.root, ("0.147.0", time.time() - 86400))
    before = [_file(target) for target in connected]
    preview = _cli("update", "--dry-run")
    assert preview["warnings"] == [] and "0.147.0" not in preview["message"]
    done = _cli("update")
    [line] = done["warnings"]
    assert "检测到 Codex 0.147.0" in line and done["message"].count(line) == 1
    assert "。。" not in done["message"]
    assert [_file(target) for target in connected] == before
    assert not {key for profile in done["profiles"] for key in profile} & {"kept"}
    removed = _cli("uninstall")
    assert removed["warnings"] == [] and "0.147.0" not in removed["message"]


def test_a_finished_operation_does_not_fail_over_what_cannot_be_read_afterwards(
        new: AdapterTarget, caplog: pytest.LogCaptureFixture) -> None:
    assert unswitched(new), "not connected over HTTP"
    (new.root / "hooks.json").write_text("{", encoding="utf-8")  # an editor in the middle of saving it
    assert unswitched(new) == ""
    assert "hooks.json" in caplog.text


def test_an_update_that_changes_the_registration_has_nothing_to_add(
        program, connected: list[AdapterTarget]) -> None:
    done = _cli("update")
    assert done["warnings"] == [] and "Codex" not in done["message"]
    assert [_called(target) for target in connected] == [set(codex_hooks.EVENTS)] * 2


def test_a_release_that_does_not_start_leaves_the_registration_as_it_was(
        program, connected: list[AdapterTarget]) -> None:
    before = [_file(target) for target in connected]
    during = []
    start = program.apply

    def apply_and_look(action, **kwargs):
        if action == "start" and not kwargs.get("dry_run"):
            during.append([bool(_called(target)) for target in connected])
        return start(action, **kwargs)

    from aiteam import runtime

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(runtime, "apply", apply_and_look)
        program.cannot_start = {"new"}
        assert _cli("update", ok=False)["reason"] == "update_reverted"
    assert during == [[True, True], [False, False]]
    assert [_file(target) for target in connected] == before

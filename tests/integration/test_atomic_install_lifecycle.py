"""The hook chain's life through the real installers (docs/atomic-install-design.md §6.1).

Every case runs the user's own entries as separate processes in a throwaway HOME
(``install_box``): install.py --update --offline of this tree or of a copy made a
version newer, the release v1.17.1 tree from ``git archive`` and its updater, the
plugin's self-heal, ``--rollback``; and the registered hook commands, through a
probe that records which module files each process loaded from the chain.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.integration.install_box import ROOT, Box, archive, checkout_copy, service_took_over

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX shell commands and links")

CHAIN = Path("hooks") / "ai-team-os"
STUB = (ROOT / "plugin" / "hooks" / "entry_stub.py").read_bytes()
BASE = "7ddd9ae20a4cbd184d00a0ea6030a376eda7ca68"  # master before the versioned layout


def _retired_hook_scripts() -> frozenset[str]:
    """install.py's RETIRED_HOOK_SCRIPTS: hook scripts an update unregisters on purpose."""
    spec = importlib.util.spec_from_file_location("_lifecycle_installer", ROOT / "install.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return frozenset(module.RETIRED_HOOK_SCRIPTS)


RETIRED = _retired_hook_scripts()


@pytest.fixture()
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


def _ok(result: subprocess.CompletedProcess[str]) -> subprocess.CompletedProcess[str]:
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    return result


def _current(config: Path) -> str:
    return (config / CHAIN / "CURRENT").read_text(encoding="utf-8").strip()


def _commands(box: Box, config: Path) -> list[tuple[str, str]]:
    return sorted(set(box.registered(config)))


def _fire_all(box: Box, config: Path, tag: str) -> set[str]:
    """Run every registered command once through the probe; the version folders the processes loaded from."""
    folders = set()
    for index, (event, command) in enumerate(_commands(box, config)):
        result, loaded = box.probe(command, event, config, box.tmp / f"probe-{tag}-{index}.json")
        assert result.returncode == 0, (command, result.stderr[-2000:])
        homes = {Path(path).parent for path in loaded}
        assert len(homes) <= 1, (command, loaded)  # one process, one version folder
        folders |= {home.name for home in homes}
    return folders


def _tree(config: Path) -> dict[str, tuple[int, int]]:
    """(mtime_ns, inode) of every file under the config folder."""
    return {path.relative_to(config).as_posix(): (path.stat().st_mtime_ns, path.stat().st_ino)
            for path in sorted(config.rglob("*")) if path.is_file() and "__pycache__" not in path.parts}


def test_l1_a_new_install_is_versioned_and_every_entry_runs_through_its_stub(box: Box) -> None:
    config = box.config("cfg")
    _ok(box.install_into(config))
    chain = config / CHAIN
    name = _current(config)
    manifest = json.loads((chain / "versions" / name / ".manifest.json").read_text(encoding="utf-8"))
    assert manifest["id"] == name and set(manifest["entries"]) <= set(manifest["files"])
    for _event, command in _commands(box, config):
        script = Path(Box.script_of(command).replace("${CLAUDE_CONFIG_DIR:-$HOME/.claude}", str(config)))
        assert script.parent == chain and script.read_bytes() == STUB
    assert not {path.name for path in chain.glob("*.py")} - set(manifest["entries"])  # no support module at the root
    assert _fire_all(box, config, "l1") == {name}


def test_l4_installing_the_same_content_again_writes_nothing(box: Box) -> None:
    config = box.config("cfg")
    _ok(box.install_into(config))
    before = _tree(config)
    result = _ok(box.install_into(config))
    assert _tree(config) == before
    assert "already current" in result.stdout and "Registration unchanged" in result.stdout


def _v1171(box: Box, config: Path) -> Path:
    """What release v1.17.1's own installer leaves in ``config`` (its tree from git archive)."""
    old = archive("v1.17.1", box.tmp / "v1.17.1")
    _ok(box.install_into(config, checkout=old))
    return old


def _flat_files(chain: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in chain.iterdir() if path.is_file()}


@pytest.mark.parametrize("source", ["v1.17.1", "master-before"], ids=["l2-release", "l3-master"])
def test_l2_l3_upgrading_a_flat_chain_keeps_it_as_the_rollback_target(box: Box, source: str) -> None:
    config = box.config("cfg")
    if source == "v1.17.1":
        _v1171(box, config)
    else:
        _ok(box.install_into(config, checkout=archive(BASE, box.tmp / "base")))
    chain = config / CHAIN
    (chain / "my_notes.txt").write_bytes(b"the user's own file\n")
    flat = _flat_files(chain)
    commands = _commands(box, config)
    if source == "v1.17.1":  # its own updater, already in memory, drives the new installer
        code = ("import importlib.util, sys, pathlib; spec = importlib.util.spec_from_file_location('u', sys.argv[1]); "
                "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); "
                "m.run_update(pathlib.Path(sys.argv[2]), config_dir=sys.argv[3], offline=True)")
        _ok(box.run([sys.executable, "-c", code, str(ROOT / "tests/fixtures/release-v1.17.1/update.py"),
                     str(box.checkout), str(config)]))
    else:
        _ok(box.install_into(config))
    retired = {(event, command) for event, command in commands
               if Path(Box.script_of(command)).name in RETIRED or service_took_over(event, command)}
    after = set(_commands(box, config))
    assert set(commands) - retired <= after  # every registered command kept, byte for byte
    assert not retired & after  # but a retired script's registrations are gone, and what the service took over
    owner = json.loads((chain / ".chain-owner.json").read_text(encoding="utf-8"))
    legacy = owner["previous"]
    assert "-legacy-" in legacy
    recorded = json.loads((chain / "versions" / legacy / ".manifest.json").read_text(encoding="utf-8"))["files"]
    import hashlib
    assert {name: hashlib.sha256(data).hexdigest() for name, data in flat.items()
            if name.endswith(".py")} == recorded  # every flat hook file is kept, byte for byte
    assert (chain / "my_notes.txt").read_bytes() == b"the user's own file\n"
    assert _fire_all(box, config, "upgraded") == {_current(config)}


def test_l7_rollback_moves_only_the_chain_and_an_update_comes_back(box: Box) -> None:
    config = box.config("cfg")
    old_tree = checkout_copy(box.tmp / "old")
    new_tree = checkout_copy(box.tmp / "new", marker="newer hook core")
    _ok(box.install_into(config, checkout=old_tree))
    first = _current(config)
    day_ago = time.time() - 2 * 86400  # only being the previous version keeps it now, not its age
    os.utime(config / CHAIN / "versions" / first, (day_ago, day_ago))
    _ok(box.install_into(config, checkout=new_tree))
    second = _current(config)
    assert first != second
    result = _ok(box.run([sys.executable, str(new_tree / "install.py"), "--rollback", "--config-dir", str(config)]))
    assert f"{second} -> {first}" in result.stdout and "full rollback" in result.stdout
    assert _current(config) == first
    assert _fire_all(box, config, "rolled-back") == {first}
    _ok(box.install_into(config, checkout=new_tree))
    assert _current(config) == second
    assert _fire_all(box, config, "again") == {second}


@pytest.mark.parametrize("kind", ["current", "record-after-switch"], ids=["before-the-switch", "after-the-switch"])
def test_l7_a_rollback_killed_between_its_writes_is_finished_by_running_it_again(box: Box, kind: str) -> None:
    """D5: the owner record names the target before the switch and drops it after. Killed right before the
    switch, or between the switch and that last record write, --rollback run again finishes the same rollback
    (killed after the switch it used to refuse: CURRENT and previous named the same version)."""
    config = box.config("cfg")
    old_tree = checkout_copy(box.tmp / "old")
    new_tree = checkout_copy(box.tmp / "new", marker="newer hook core")
    _ok(box.install_into(config, checkout=old_tree))
    first = _current(config)
    _ok(box.install_into(config, checkout=new_tree))
    second = _current(config)
    killer = box.tmp / "killer.py"
    killer.write_text(KILLER, encoding="utf-8")
    rollback = [str(new_tree / "install.py"), "--rollback", "--config-dir", str(config)]
    assert box.run([sys.executable, str(killer), kind, *rollback]).returncode == 9
    assert _current(config) == (second if kind == "current" else first)
    result = _ok(box.run([sys.executable, *rollback]))
    assert f"{second} -> {first}" in result.stdout
    owner = json.loads((config / CHAIN / ".chain-owner.json").read_text(encoding="utf-8"))
    assert _current(config) == first and owner["previous"] == second and "rollback_to" not in owner
    assert _fire_all(box, config, "resumed") == {first}
    _ok(box.run([sys.executable, *rollback]))  # a second rollback returns
    assert _current(config) == second


def test_l7_nothing_to_roll_back_to_is_refused_and_named(box: Box) -> None:
    config = box.config("cfg")
    _ok(box.install_into(config))
    result = box.run([sys.executable, str(box.checkout / "install.py"), "--rollback", "--config-dir", str(config)])
    assert result.returncode == 1 and "no previous version" in result.stdout


def test_l8_downgrading_to_v1_17_1_and_upgrading_again_keeps_every_entry_running(box: Box) -> None:
    config = box.config("cfg")
    _ok(box.install_into(config))
    old = archive("v1.17.1", box.tmp / "v1.17.1")
    _ok(box.install_into(config, checkout=old))
    for index, (event, command) in enumerate(_commands(box, config)):
        assert box.fire(command, event, config).returncode == 0, command
    _ok(box.install_into(config))
    assert _fire_all(box, config, "l8") == {_current(config)}


def _plugin(box: Box, version: str, marker: str) -> Path:
    plugin = box.tmp / "plugin-cache" / version
    shutil.copytree(ROOT / "plugin" / "hooks", plugin / "hooks", ignore=shutil.ignore_patterns("__pycache__"))
    (plugin / ".claude-plugin").mkdir()
    (plugin / ".claude-plugin" / "plugin.json").write_text(json.dumps({"version": version}), encoding="utf-8")
    with (plugin / "hooks" / "hook_core.py").open("a", encoding="utf-8") as stream:
        stream.write(f"\n# {marker}\n")
    return plugin


def _self_heal(box: Box, config: Path, plugin: Path, **extra: str) -> subprocess.CompletedProcess[str]:
    return _ok(box.run([sys.executable, str(plugin / "hooks" / "auto_install.py")], config=config,
                       stdin=json.dumps({"session_id": "s", "source": "startup", "cwd": str(box.tmp)}),
                       CLAUDE_PLUGIN_ROOT=str(plugin), PYTHONPATH=str(ROOT / "src"), **extra))


def test_l9_the_plugin_chain_follows_the_plugin_and_never_a_source_chain(box: Box) -> None:
    config = box.config("cfg")
    (box.home / ".aiteam").mkdir()
    _self_heal(box, config, _plugin(box, "0.0.1", "plugin build one"))
    first = _current(config)
    owner = json.loads((config / CHAIN / ".chain-owner.json").read_text(encoding="utf-8"))
    assert owner["installed_by"] == "plugin"
    _self_heal(box, config, _plugin(box, "0.0.2", "plugin build two"))
    second = _current(config)
    assert second != first and second.startswith("0.0.2-")
    assert _fire_all(box, config, "plugin") == {second}
    source = box.config("source-owned")
    _ok(box.install_into(source))
    before = _current(source)
    _self_heal(box, source, _plugin(box, "0.0.3", "plugin build three"))
    assert _current(source) == before
    # W5: a plugin ahead of the package, with pip unable to run (no git), still leaves a source chain alone.
    no_git = box.tmp / "no-git-bin"
    no_git.mkdir()
    _self_heal(box, source, _plugin(box, "99.0.0", "plugin build ahead"), PATH=str(no_git))
    assert _current(source) == before


def test_l14_an_update_killed_between_the_two_switches_leaves_each_folder_whole_and_converges(box: Box) -> None:
    """D3's two phases: every folder prepared, then switched one after another. Killed right before the
    second folder's switch, the first runs the new version and the second the old one, each whole; the
    next update brings both to the same version."""
    tree = checkout_copy(box.tmp / "tree")
    first, second = box.config("cfg-one"), box.config("cfg-two")
    _ok(box.install_into(first, checkout=tree))
    _ok(box.install_into(second, checkout=tree))
    old = _current(first)
    core = tree / "plugin" / "hooks" / "hook_core.py"
    core.write_text(core.read_text(encoding="utf-8") + "\n# next build\n", encoding="utf-8")
    killer = box.tmp / "killer.py"
    killer.write_text(KILLER, encoding="utf-8")
    killed = box.run([sys.executable, str(killer), "second-switch", str(tree / "install.py"), "--update",
                      "--offline"], config=first)
    assert killed.returncode == 9, killed.stdout[-2000:] + killed.stderr[-2000:]
    new = _current(first)
    assert new != old and _current(second) == old
    assert _fire_all(box, first, "l14-first") == {new} and _fire_all(box, second, "l14-second") == {old}
    _ok(box.run([sys.executable, str(tree / "install.py"), "--update", "--offline"], config=first))
    assert _current(first) == _current(second) == new
    assert _fire_all(box, second, "l14-again") == {new}


# Runs a script as `python3 <script> ...` would; at the first rename onto any CURRENT it writes, for each config
# folder in argv[2] (os.pathsep-separated), what its version folders and owner record held at that moment.
PREPARED = """
import json, os, re, runpy, sys
log, roots, script = sys.argv[1], sys.argv[2].split(os.pathsep), sys.argv[3]
state = {"done": False}
def hook(event, args):
    if state["done"] or event != "os.rename" or not re.search(r"/hooks/ai-team-os/CURRENT$", str(args[1])):
        return
    state["done"] = True
    seen = {}
    for root in roots:
        chain = os.path.join(root, "hooks", "ai-team-os")
        versions = os.path.join(chain, "versions")
        with open(os.path.join(chain, ".chain-owner.json")) as stream:
            owner = json.load(stream)
        seen[root] = {"owner": owner, "versions": {name: sorted(os.listdir(os.path.join(versions, name)))
                                                    for name in os.listdir(versions)}}
    with open(log, "w") as stream:
        json.dump(seen, stream)
sys.addaudithook(hook)
sys.argv = [script, *sys.argv[4:]]
runpy.run_path(script, run_name="__main__")
"""


def test_l14_one_update_switches_every_config_folder_this_checkout_installed(box: Box) -> None:
    """D3's two phases: by the first switch of either folder, both folders hold the new version folder whole and
    an owner record naming the version they switch from; then both switch."""
    tree = checkout_copy(box.tmp / "tree")
    first, second = box.config("cfg-one"), box.config("cfg-two")
    _ok(box.install_into(first, checkout=tree))
    _ok(box.install_into(second, checkout=tree))
    old = _current(first)
    core = tree / "plugin" / "hooks" / "hook_core.py"
    core.write_text(core.read_text(encoding="utf-8") + "\n# next build\n", encoding="utf-8")
    runner, log = box.tmp / "prepared.py", box.tmp / "prepared.json"
    runner.write_text(PREPARED, encoding="utf-8")
    result = _ok(box.run([sys.executable, str(runner), str(log), os.pathsep.join(map(str, (first, second))),
                          str(tree / "install.py"), "--update", "--offline"], config=first))
    assert "Switched 2/2" in result.stdout
    new = _current(first)
    assert _current(second) == new != old
    manifest = json.loads((first / CHAIN / "versions" / new / ".manifest.json").read_text(encoding="utf-8"))
    at_first_switch = json.loads(log.read_text(encoding="utf-8"))
    for folder in (first, second):
        seen = at_first_switch[str(folder)]
        assert seen["versions"][new] == sorted([*manifest["files"], ".manifest.json"]), folder
        assert seen["owner"]["previous"] == old and seen["owner"]["version"] == manifest["version"], folder


def test_l16_cleanup_keeps_current_previous_recent_and_modified_versions(box: Box) -> None:
    config = box.config("cfg")
    trees = [checkout_copy(box.tmp / f"t{index}", marker=f"build {index}") for index in range(4)]
    names = []
    for tree in trees[:3]:
        _ok(box.install_into(config, checkout=tree))
        names.append(_current(config))
    versions = config / CHAIN / "versions"
    day_ago = time.time() - 2 * 86400
    for name in names[:2]:
        os.utime(versions / name, (day_ago, day_ago))
    assert sorted(path.name for path in versions.iterdir()) == sorted(names)
    _ok(box.install_into(config, checkout=trees[3]))
    left = sorted(path.name for path in versions.iterdir())
    assert names[0] not in left and names[1] not in left  # older than a day and neither current nor previous
    assert names[2] in left and _current(config) in left  # previous and current
    # a modified old version folder is kept and named
    (versions / names[2] / "hook_core.py").write_bytes(b"edited by hand\n")
    os.utime(versions / names[2], (day_ago, day_ago))
    result = _ok(box.install_into(config, checkout=trees[0]))
    assert names[2] in [path.name for path in versions.iterdir()]
    assert "hook_core.py was modified" in result.stdout


WINDOW_ENTRY = """
import importlib.util, os, time
here = os.path.dirname(os.path.abspath(__file__))
pointer = os.path.join(os.path.dirname(os.path.dirname(here)), "CURRENT")
def load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(here, name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.MARK
first = load("hook_core")
with open(pointer) as stream:
    seen = stream.read()
switched, deadline = "no-switch", time.monotonic() + 60
while time.monotonic() < deadline:  # until the installer switched CURRENT under this process
    with open(pointer) as stream:
        if stream.read() != seen:
            switched = "switched"
            break
print(first, load("user_notice_mark"), switched)
"""

SWITCHER = """
import importlib.util, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("hv", sys.argv[1])
hv = importlib.util.module_from_spec(spec)
sys.modules["hv"] = hv
spec.loader.exec_module(hv)
root, chain, stop, entry = Path(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4]), sys.argv[5].encode()
core = Path(hv.__file__).with_name("hook_core.py").read_bytes()
releases = [hv.Release(mark, {"hook_core.py": core + f"\\nMARK = {mark!r}\\n".encode(),
                              "user_notice_mark.py": f"MARK = {mark!r}\\n".encode(), "window_entry.py": entry},
                       ("window_entry.py",)) for mark in ("A", "B")]
flips = 0
for release in releases:
    hv.apply(hv.plan(root, chain, release, installed_by="source"))
print("ready", flush=True)
while not stop.exists():
    hv.apply(hv.plan(root, chain, releases[flips % 2], installed_by="source"))
    flips += 1
print(flips, flush=True)
"""


def test_l6_a_hook_process_loads_one_version_while_versions_switch_under_it(box: Box) -> None:
    """Two versions flip under 32 concurrent hook processes; each loads a module, waits for a switch, loads another."""
    import concurrent.futures

    config = box.config("cfg")
    _ok(box.install_into(config))
    chain, stop = config / CHAIN, box.tmp / "stop"
    (box.tmp / "switch.py").write_text(SWITCHER, encoding="utf-8")
    store = ROOT / "src" / "aiteam" / "hooks" / "hook_versions.py"
    flipper = subprocess.Popen([sys.executable, str(box.tmp / "switch.py"), str(store), str(config), str(chain),
                                str(stop), WINDOW_ENTRY], stdout=subprocess.PIPE, text=True, env=box.env_for(config))
    try:
        assert flipper.stdout.readline().strip() == "ready"

        def run(_index: int) -> str:
            done = subprocess.run([sys.executable, str(chain / "window_entry.py")], capture_output=True, text=True,
                                  env=box.env_for(config), timeout=120)
            return done.stdout.strip() if done.returncode == 0 else f"exit {done.returncode}: {done.stderr[-300:]}"

        with concurrent.futures.ThreadPoolExecutor(max_workers=32) as pool:
            seen = list(pool.map(run, range(192)))
    finally:
        stop.touch()
        flips = int((flipper.communicate(timeout=120)[0] or "0").split()[-1])
    assert all(line.endswith(" switched") for line in seen), [line for line in seen if "switched" not in line][:5]
    marks = [line.rsplit(" ", 1)[0] for line in seen]  # every process saw CURRENT change between its two loads
    mixed = [mark for mark in marks if mark not in ("A A", "B B")]
    assert not mixed, mixed[:5]
    assert flips > 0 and {"A A", "B B"} <= set(marks)  # both versions ran


KILLER = """
import os, re, runpy, sys
kind, script = sys.argv[1], sys.argv[2]
PATTERNS = {
    "versions": r"/hooks/ai-team-os/versions/", "stub": r"/hooks/ai-team-os/[^/]+[.]py$",
    "owner": r"/hooks/ai-team-os/[.]chain-owner[.]json$", "current": r"/hooks/ai-team-os/CURRENT$",
    "settings": r"/settings[.]json$", "assets": r"/(agents|skills|commands)/|/loop[.]md$",
    "record": r"/installs[.]json$", "second-switch": r"/cfg-two/hooks/ai-team-os/CURRENT$",
    "record-after-switch": r"/hooks/ai-team-os/[.]chain-owner[.]json$",
}
AFTER = {"record-after-switch": r"/hooks/ai-team-os/CURRENT$"}  # armed only once a rename onto this happened
state = {"armed": kind not in AFTER}
def hook(event, args):
    if event != "os.rename":
        return
    if state["armed"] and re.search(PATTERNS[kind], str(args[1])):
        os._exit(9)  # before this write: the step before it is the last one done
    state["armed"] = state["armed"] or bool(re.search(AFTER.get(kind, "$^"), str(args[1])))
sys.addaudithook(hook)
sys.argv = [script, *sys.argv[3:]]
runpy.run_path(script, run_name="__main__")
"""
TEMPORARY = r"^[.].+[.][0-9a-f]{12}$"  # what managed_paths writes before its rename


def _state(config: Path) -> dict[str, object]:
    """Every file under the config folder by its bytes; the owner record without its time, no temporary file."""
    import re
    state: dict[str, object] = {}
    for path in sorted(config.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or re.match(TEMPORARY, path.name):
            continue
        data: object = path.read_bytes()
        if path.name == ".chain-owner.json":
            data = {key: value for key, value in json.loads(data).items() if key != "installed_at"}
        state[path.relative_to(config).as_posix()] = data
    return state


def _killed(box: Box, config: Path, kind: str, tree: Path) -> subprocess.CompletedProcess[str]:
    killer = box.tmp / "killer.py"
    killer.write_text(KILLER, encoding="utf-8")
    return box.run([sys.executable, str(killer), kind, str(tree / "install.py"), "--update", "--offline",
                    "--config-dir", str(config)])


@pytest.mark.parametrize("kind", ["stub", "owner", "current", "settings", "assets", "record"])
def test_l5_a_first_install_killed_at_any_step_boundary_runs_and_converges(box: Box, kind: str) -> None:
    reference = box.config("reference")
    _ok(box.install_into(reference))
    config = box.config("cfg")
    assert _killed(box, config, kind, box.checkout).returncode == 9
    if (config / "settings.json").exists():
        folders = _fire_all(box, config, f"killed-{kind}")
        assert len(folders) <= 1
    _ok(box.install_into(config))
    assert _state(config) == _state(reference)


@pytest.mark.parametrize("kind", ["versions", "owner", "current", "record"])
def test_l5_an_update_killed_at_any_step_boundary_runs_one_version_and_converges(box: Box, kind: str) -> None:
    old_tree = checkout_copy(box.tmp / "old")
    new_tree = checkout_copy(box.tmp / "new", marker="next build")
    command = new_tree / "plugin" / "commands" / "os-help.md"
    command.write_bytes(command.read_bytes() + b"\nA newer command text.\n")  # assets change with the version
    reference, config = box.config("reference"), box.config("cfg")
    for folder in (reference, config):
        _ok(box.install_into(folder, checkout=old_tree))
    _ok(box.install_into(reference, checkout=new_tree))
    before = _current(config)
    assert _killed(box, config, kind, new_tree).returncode == 9
    running = _current(config)
    assert running == (before if kind in ("versions", "owner", "current") else _current(reference))
    if running == before:  # code first, assets after: nothing of the new version's assets before the switch
        shipped_before = (old_tree / "plugin" / "commands" / "os-help.md").read_bytes()
        assert (config / "commands" / "os-help.md").read_bytes() == shipped_before
    assert _fire_all(box, config, f"update-killed-{kind}") == {running}
    _ok(box.install_into(config, checkout=new_tree))
    assert _state(config) == _state(reference)


# Runs scripts/uninstall.py in this process with sys.executable replaced by a stand-in that answers every call
# with exit 1 (so the package probe finds nothing and pip never runs). Before every file the uninstaller removes,
# renames or rewrites, it checks what a session would see at that moment: every script the settings.json on disk
# registers from the chain exists, and the next command the session runs, as Claude Code runs it, does not exit 2.
# The session holds the registration it read before the uninstall until RELOAD seconds after settings.json
# changed (a running Claude Code session picks a change up within about a second, design §3.5).
UNINSTALL_WATCHER = """
import json, os, runpy, subprocess, sys, time
stand_in, log, chain, reload_after, script = sys.argv[1:6]
sys.executable = stand_in
settings = os.path.join(os.path.dirname(os.path.dirname(chain)), "settings.json")
marker = "/hooks/ai-team-os/"
state = {"busy": False, "turn": 0, "held": None, "changed": None}
def registered():
    try:
        with open(settings, encoding="utf-8") as stream:
            hooks = json.load(stream).get("hooks", {})
    except (OSError, ValueError):
        return []
    return [hook["command"] for groups in hooks.values() for group in groups for hook in group.get("hooks", [])
            if marker in hook.get("command", "")]
def look(event, args):
    if state["busy"] or event not in ("os.rename", "os.remove", "os.rmdir"):
        return
    state["busy"] = True
    try:
        commands = registered()
        if state["held"] is None:
            state["held"] = commands
        if event == "os.rename" and str(args[1]).endswith(os.sep + "settings.json"):
            state["changed"] = time.time()
        since = None if state["changed"] is None else time.time() - state["changed"]
        session = state["held"] if since is not None and since < float(reload_after) else commands
        missing = sorted({c.split(marker, 1)[1].split('"')[0] for c in commands}
                         - {name for name in os.listdir(chain)} if os.path.isdir(chain) else
                         {c.split(marker, 1)[1].split('"')[0] for c in commands})
        fired = None
        if session:
            command = session[state["turn"] % len(session)]
            state["turn"] += 1
            done = subprocess.run(["/bin/sh", "-c", command], input="{}", capture_output=True, text=True, timeout=60)
            fired = [command, done.returncode, done.stderr[-300:]]
        with open(log, "a", encoding="utf-8") as stream:
            stream.write(json.dumps({"event": event, "path": str(args[0]), "missing": missing, "fired": fired,
                                     "since": since}) + "\\n")
    finally:
        state["busy"] = False
sys.addaudithook(look)
sys.argv = [script, *sys.argv[6:]]
runpy.run_path(script, run_name="__main__")
"""


def test_l13_uninstall_withdraws_the_registration_before_any_registered_script_goes(box: Box) -> None:
    """Design §3.5 (W6, lifetime rule): while settings.json, or the copy a running session still holds,
    registers a chain script, the script is there; hooks fired all through the uninstall never exit 2
    (Claude Code takes 2 as a block, on PreToolUse of every tool call)."""
    config = box.config("cfg")
    _ok(box.install_into(config))
    stand_in, log, watcher = box.tmp / "python-stand-in", box.tmp / "l13.jsonl", box.tmp / "watcher.py"
    stand_in.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    stand_in.chmod(0o755)
    watcher.write_text(UNINSTALL_WATCHER, encoding="utf-8")
    reload_after = "1.0"  # the session's reload delay; the uninstaller is told to wait as long
    result = box.run([sys.executable, str(watcher), str(stand_in), str(log), str(config / CHAIN), reload_after,
                      str(ROOT / "scripts" / "uninstall.py"), "--config-dir", str(config)],
                     config=config, AITEAM_API_URL="http://os-api.invalid:8000",
                     AITEAM_HOOK_SETTLE_SECONDS=reload_after)
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    seen = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    chain_events = [line for line in seen if f"/{CHAIN.as_posix()}/" in line["path"]]
    fired = [line["fired"] for line in seen if line["fired"]]
    assert chain_events and fired, "the uninstaller removed the chain while hooks fired"
    assert all(line["since"] is not None and line["since"] >= float(reload_after) for line in chain_events), \
        "a chain file went while a session still held the withdrawn registration"
    assert [line for line in seen if line["missing"]] == [], "a registered script was gone"
    assert [run for run in fired if run[1] == 2] == [], "a registered command exited 2"
    assert not os.path.exists(config / CHAIN) and box.registered(config) == []


def _best_seconds(work, rounds: int = 7, repeat: int = 40) -> float:
    """The least time one call of ``work`` took, over ``rounds`` batches of ``repeat`` calls."""
    best = float("inf")
    for _round in range(rounds):
        started = time.perf_counter()
        for _ in range(repeat):
            work()
        best = min(best, (time.perf_counter() - started) / repeat)
    return best


def test_l15_the_stub_costs_under_two_milliseconds(box: Box) -> None:
    """What running send_event through its stub adds to running it directly, on a real installed chain.

    A direct run compiles send_event.py; a run through the stub compiles the stub, then runs its
    binding (read CURRENT, check the folder, resolve and compile send_event.py). The difference is
    timed in this process, the least of several batches: a whole hook process costs about 40 ms, and
    under the suite's parallel load its time swings by several ms either way, burying a 1 ms cost.
    """
    import ast

    config = box.config("cfg")
    _ok(box.install_into(config))
    stub = config / CHAIN / "send_event.py"
    entry = config / CHAIN / "versions" / _current(config) / "send_event.py"
    stub_source, entry_source = stub.read_bytes(), entry.read_bytes()
    binding = next(node for node in ast.parse(stub_source).body
                   if isinstance(node, ast.FunctionDef) and node.name == "_aiteam_entry")
    scope = {"os": os, "sys": sys, "__file__": str(stub)}
    exec(compile(ast.Module([binding], []), str(stub), "exec"), scope)
    argv0, path0 = sys.argv[0], sys.path[0]

    def through_stub() -> None:
        compile(stub_source, str(stub), "exec", dont_inherit=True)
        scope["__file__"] = str(stub)
        scope["_aiteam_entry"]()

    try:
        assert scope["_aiteam_entry"]().co_filename == os.path.realpath(entry)  # the binding found its entry
        cost = _best_seconds(through_stub) - _best_seconds(
            lambda: compile(entry_source, str(entry), "exec", dont_inherit=True))
    finally:
        sys.argv[0], sys.path[0] = argv0, path0
    assert cost < 0.002, f"stub costs {cost * 1000:.3f} ms"

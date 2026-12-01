"""I37 (scripts/check_single_judge.py): the whole tree is scanned, every spelling is caught, the lists only shrink.

Each case builds a scratch tree (with stand-ins for every abstraction module at its
real paths: managed_paths in both hook folders and its services name, the template
ledger and registry), plants one spelling and expects exactly that hit.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
ENTRY = "scripts/entry.py"
# managed_paths: one copy per hook folder (I1) and the package's name for it (design D8).
MANAGED_PATHS = ("plugin/hooks/managed_paths.py", "src/aiteam/hooks/managed_paths.py",
                 "src/aiteam/services/managed_paths.py")


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "check_single_judge.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses resolve the module through sys.modules
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def judge(tmp_path, monkeypatch):
    module = _load("check_single_judge_under_test")
    for relative in module.ABSTRACTIONS:
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_text("import os\ndef inspect(r, t):\n    return os.lstat(t)\n"
                                         "def write_bytes(r, t, d):\n    t.write_bytes(d)\n", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "docs").mkdir()
    monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setattr(module, "SCANNED", ("src/**/*.py", "scripts/**/*.py"))
    monkeypatch.setattr(module, "EXEMPT", {})

    def run(source: str = "", *, path: str = ENTRY, files: dict[str, str] | None = None) -> list[str]:
        for relative, text in {path: source, **(files or {})}.items():
            (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / relative).write_text(text, encoding="utf-8")
        hits, stale, errors, _entries = module.scan()
        return [*map(str, hits), *stale, *errors]

    return module, run


@pytest.mark.parametrize(("source", "what"), [
    ("import os\ndef f(p):\n    return os.path.lexists(p)\n", "judge .lexists"),
    ("def f(p):\n    return p.is_symlink()\n", "judge .is_symlink"),
    ("import os\ndef f(p):\n    return os.path.islink(p)\n", "judge .islink"),
    ("from os.path import lexists as there\ndef f(p):\n    return there(p)\n", "judge there"),
    ("from stat import S_ISLNK\n", "judge import S_ISLNK"),
    ("import os\ndef f(p):\n    return getattr(os, 'lstat')(p)\n", 'judge "lstat"'),
    ("import os\ndef f(p):\n    return getattr(os, 'l' + 'stat')(p)\n", 'judge "lstat"'),
    ("def f(entry):\n    return entry.is_dir(follow_symlinks=False)\n", "judge follow_symlinks="),
    ("def f(m, r, t):\n    return m.find_link(r, t)\n", "judge .find_link"),
], ids=["attribute", "method", "islink", "import-alias", "import-name", "getattr-string", "folded-string",
        "follow-keyword", "find_link"])
def test_every_judge_spelling_is_flagged_in_any_module(judge, source, what) -> None:
    _module, run = judge
    hits = run(source)
    assert any(hit.endswith(what) for hit in hits) and all(" judge " in hit for hit in hits), hits


@pytest.mark.parametrize("source", [
    "def f(ledgers, root):\n    return root / ledgers.LEDGER_RELATIVE\n",
    "def f(root):\n    return root / 'plugin' / 'agents'\n",
    "def f(baseline):\n    return baseline.plugin / 'agents'\n",
    "def f(plugin_dir):\n    return plugin_dir / 'agents' / 'x.md'\n",
    "from pathlib import Path\nX = Path('plugin', 'agents')\n",
    "from pathlib import Path as P\nX = P('plugin', 'agents')\n",
    "def f(root):\n    return root / 'plugin/agents'\n",
    "def f(root):\n    return root / 'config/agent-template-ledger.json'\n",
    "DIRS = ('agents', 'commands')\ndef f(root):\n    plugin = root / 'plugin'\n"
    "    return [plugin / name for name in DIRS]\n",
    "AGENTS = 'agents'\ndef f(root):\n    return (root / 'plugin') / AGENTS\n",
], ids=["ledger-constant", "plugin-agents", "plugin-attribute", "plugin-variable", "path-call", "path-alias",
        "one-string", "ledger-literal", "loop-over-tuple", "bound-constant"])
def test_every_source_spelling_is_flagged(judge, source) -> None:
    _module, run = judge
    hits = run(source)
    assert hits and all(" source " in hit for hit in hits), hits


def test_agents_alone_and_a_deeper_agents_folder_are_not_a_template_source(judge) -> None:
    _module, run = judge
    assert run("def f(home):\n    return home / 'agents'\n") == []
    assert run("SHIPPED = 'harness/codex/agents'\ndef f(plugin_dir):\n    return plugin_dir / SHIPPED\n") == []


@pytest.mark.parametrize(("source", "what"), [
    ("def f(p):\n    p.write_text('x')\n", ".write_text()"),
    ("def f(p):\n    with open(p, 'w') as s:\n        s.write('x')\n", "open(…, 'w')"),
    ("def f(p, mode):\n    return open(p, mode)\n", "open(…, '?')"),
    ("import os\ndef f(p):\n    os.open(p, os.O_WRONLY | os.O_CREAT)\n", "open(…, 'O_WRONLY')"),
    ("from shutil import copy2 as clone\ndef f(a, b):\n    clone(a, b)\n", "copy2()"),
    ("import shutil as sh\ndef f(p):\n    sh.rmtree(p)\n", "shutil.rmtree()"),
    ("import os\ndef f(a, b):\n    os.replace(a, b)\n", "os.replace()"),
    ("def f(a, b):\n    a.replace(b)\n", ".replace()"),
    ("def f(p):\n    getattr(p, 'unlink')()\n", 'getattr(…, "unlink")'),
], ids=["write_text", "open-w", "open-variable-mode", "os-open", "import-alias", "module-alias", "os-replace",
        "path-replace", "getattr"])
def test_a_write_counts_in_a_module_that_reaches_a_managed_folder(judge, source, what) -> None:
    _module, run = judge
    managed = "from aiteam.paths import cc_config_dir\n" + source
    hits = run(managed)
    assert hits and all(" write " in hit for hit in hits) and any(hit.endswith(what) for hit in hits), hits
    assert run(source) == []  # the same write where no managed folder is reached: not this check's


def test_str_replace_and_reads_are_not_writes(judge) -> None:
    _module, run = judge
    source = ("import os\nfrom aiteam.paths import codex_home\ndef f(p, url, o):\n    p.read_text()\n"
              "    open(p).read()\n    o.open(url)\n    return str(p).replace('a', 'b')\n")
    assert run(source) == []


def test_the_abstraction_itself_is_not_a_write_however_it_is_reached(judge) -> None:
    _module, run = judge
    loaded = ("import importlib.util\nfrom aiteam.paths import cc_config_dir\n"
              "def _managed():\n    spec = importlib.util.spec_from_file_location('m', 'services/managed_paths.py')\n"
              "    return spec\n"
              "managed = _managed()\n"
              "def f(t):\n    managed.write_bytes(cc_config_dir(), t, b'x')\n")
    imported = ("from aiteam.paths import cc_config_dir\nfrom aiteam.services import managed_paths\n"
                "def f(t):\n    managed_paths.write_bytes(cc_config_dir(), t, b'x')\n")
    assert run(loaded) == [] and run(imported) == []


def test_the_hook_folder_copy_is_the_abstraction_when_a_hook_loads_it_beside_itself(judge, monkeypatch) -> None:
    """A hook cannot import the package: it loads managed_paths.py from its own folder (design D8)."""
    module, run = judge
    assert set(MANAGED_PATHS) <= module.ABSTRACTIONS
    monkeypatch.setattr(module, "SCANNED", ("src/**/*.py", "scripts/**/*.py", "plugin/hooks/**/*.py"))
    hook = ("import importlib.util, os\n"
            "def _managed():\n"
            "    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'managed_paths.py')\n"
            "    spec = importlib.util.spec_from_file_location('managed_paths', path)\n"
            "    loaded = importlib.util.module_from_spec(spec)\n"
            "    spec.loader.exec_module(loaded)\n"
            "    return loaded\n"
            "def f(core, t):\n    _managed().write_bytes(core.cc_config_dir(), t, b'x')\n")
    assert run(hook, path="plugin/hooks/hook_x.py") == []
    direct = hook + "def g(core):\n    (core.cc_config_dir() / 'x').write_text('y')\n"
    assert run(direct, path="plugin/hooks/hook_x.py") == ["plugin/hooks/hook_x.py:11 g: write .write_text()"]


def test_a_write_in_another_module_reached_with_a_managed_path_is_reported_there(judge) -> None:
    _module, run = judge
    helper = "def save(target, text):\n    target.write_text(text)\n\ndef log(line):\n    open('/tmp/x', 'a')\n"
    caller = ("from aiteam.paths import cc_config_dir\nfrom aiteam.services.helper import save, log\n"
              "def edit():\n    home = cc_config_dir() / 'agents'\n    save(home / 'x.md', 'y')\n    log('done')\n")
    hits = run(caller, path="src/aiteam/api/caller.py", files={"src/aiteam/services/helper.py": helper})
    assert len(hits) == 1, hits
    assert hits[0].startswith("src/aiteam/services/helper.py:2 save: write .write_text()")
    assert "src/aiteam/api/caller.py" in hits[0]
    harmless = caller.replace("save(home / 'x.md', 'y')", "save(Path('/tmp/x'), 'y')")
    assert run(harmless, path="src/aiteam/api/caller.py") == []


def test_an_exemption_covers_its_alternatives_and_each_must_still_match(judge, monkeypatch) -> None:
    module, run = judge
    monkeypatch.setattr(module, "EXEMPT", {(f"{ENTRY}|scripts/gone.py", "outer|vanished", "judge"): "reason (task)"})
    nested = "def outer(p):\n    def inner():\n        return p.lstat()\n    return inner()\n"
    stale = run(nested)
    assert len(stale) == 2 and all("不再命中" in line for line in stale), stale
    assert any("scripts/gone.py" in line for line in stale) and any("vanished" in line for line in stale)
    monkeypatch.setattr(module, "EXEMPT", {(ENTRY, "outer", "judge"): "reason (task)"})
    assert run(nested) == []
    assert run("def outer(p):\n    return p.lstat()\ndef other(p):\n    return p.lstat()\n") \
        == [f"{ENTRY}:4 other: judge .lstat"]


def test_an_exemption_is_per_kind(judge, monkeypatch) -> None:
    module, run = judge
    monkeypatch.setattr(module, "EXEMPT", {(ENTRY, "*", "judge"): "reason (task)"})
    hits = run("from aiteam.paths import codex_home\ndef f(p):\n    p.lstat()\n    p.unlink()\n")
    assert hits == [f"{ENTRY}:4 f: write .unlink()"]


def test_the_entry_list_in_the_design_doc_is_generated(judge, tmp_path) -> None:
    module, run = judge
    run("from aiteam.services import managed_paths\ndef f(r, t):\n    return managed_paths.inspect(r, t)\n")
    doc = tmp_path / module.DOC
    doc.write_text(f"# x\n\n{module.DOC_BEGIN}\nhand-written\n{module.DOC_END}\n", encoding="utf-8")
    assert module.main([]) == 1
    assert module.main(["--write-doc"]) == 0 and module.main([]) == 0
    assert f"| `{ENTRY}` | `f`（managed_paths.inspect） |" in doc.read_text(encoding="utf-8")


def test_the_real_tree_is_clean() -> None:
    module = _load("check_single_judge_real")
    hits, stale, errors, entries = module.scan()
    assert (hits, stale, errors) == ([], [], [])
    assert not set(MANAGED_PATHS) & set(entries) and "scripts/codex_adapter.py" in entries

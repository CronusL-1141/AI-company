"""I35 / I36 / I23 and the generator that feeds them (scripts/check_agent_templates.py,
scripts/check_project_agents.py, scripts/gen_agent_templates.py).

Each check runs against a scratch copy of the real template sources, shipped
templates and ledger (the module paths are pointed at the copy), so every case
starts green and breaks exactly one thing.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"{name}_under_test", ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Scratch plugin/ with the real sources, shipped templates and ledger; both scripts aimed at it."""
    plugin = tmp_path / "plugin"
    shutil.copytree(ROOT / "plugin" / "agent-templates", plugin / "agent-templates")
    shutil.copytree(ROOT / "plugin" / "agents", plugin / "agents")
    shutil.copytree(ROOT / "plugin" / "harness" / "codex" / "agents", plugin / "harness" / "codex" / "agents")
    (plugin / "config").mkdir()
    shutil.copy2(ROOT / "plugin" / "config" / "agent-template-ledger.json", plugin / "config")
    shutil.copy2(ROOT / "plugin" / "config" / "agent-template-aliases.json", plugin / "config")
    shutil.copy2(ROOT / "plugin" / "config" / "asset-ledger.json", plugin / "config")
    check, gen = _load("check_agent_templates"), _load("gen_agent_templates")
    for module in (check, gen):
        _redirect_ledgers(monkeypatch, module, plugin)
    monkeypatch.setattr(check, "ALIASES", plugin / "config" / "agent-template-aliases.json")
    for module in (check, gen):  # tmp_path is no git repository: the source-archive case
        monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setattr(gen, "history_versions", lambda: None)  # history unreadable (shallow or no git)
    return plugin, check, gen


def _redirect_ledgers(monkeypatch, module, plugin: Path) -> None:
    """Point every path the generator writes into the copy: a constant left on the real tree gets rewritten
    from the copy's sources (the asset ledger once lost every shipped entry that way)."""
    monkeypatch.setattr(module, "SOURCES", plugin / "agent-templates")
    monkeypatch.setattr(module, "SHIPPED", plugin / "agents")
    monkeypatch.setattr(module, "LEDGER", plugin / "config" / "agent-template-ledger.json")
    monkeypatch.setattr(module, "ASSET_LEDGER", plugin / "config" / "asset-ledger.json")


def _edit(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text, old
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def test_real_tree_is_green(tree) -> None:
    _plugin, check, _gen = tree
    assert check.check_dist() == []
    assert check.check_ledger() == []


def test_hand_edit_of_a_shipped_template_is_red(tree) -> None:
    plugin, check, _gen = tree
    _edit(plugin / "agents" / "builder.md", "不加特判", "不加特殊判断")
    assert any("不等于模板源的默认合成" in p for p in check.check_dist())


def test_source_edit_without_regeneration_is_red_until_generated(tree) -> None:
    plugin, check, gen = tree
    _edit(plugin / "agent-templates" / "researcher.md", "交卷前删掉", "交卷前全部删掉")
    assert any("researcher.md 不等于" in p for p in check.check_dist())
    gen.regenerate_shipped()
    assert check.check_dist() == []
    assert any("当前字节没进账本" in p for p in check.check_ledger())
    gen.regenerate_ledger()
    assert check.check_ledger() == []


def test_dropping_a_frozen_slot_is_red(tree) -> None:
    plugin, check, gen = tree
    source = plugin / "agent-templates" / "builder.md"
    _edit(source, "<!-- slot:switches -->\n<!-- /slot -->\n", "")
    gen.regenerate_shipped()
    assert any("冻结槽位 `switches` 不见了" in p for p in check.check_dist())


def test_renaming_a_slot_needs_an_alias(tree) -> None:
    plugin, check, gen = tree
    _edit(plugin / "agent-templates" / "builder.md", "<!-- slot:commit -->", "<!-- slot:delivery -->")
    gen.regenerate_shipped()
    problems = check.check_dist()
    assert any("冻结槽位 `commit` 不见了" in p for p in problems)
    assert any("`delivery`" in p and "没登记" in p for p in problems)
    registry_path = plugin / "agent-templates" / "slots.json"
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    registry["frozen"]["builder"].append("delivery")
    registry["aliases"] = {"builder": {"commit": "delivery"}}
    registry_path.write_text(json.dumps(registry), encoding="utf-8")
    assert check.check_dist() == []


def test_shared_code_health_section_must_stay_identical(tree) -> None:
    plugin, check, gen = tree
    _edit(plugin / "agent-templates" / "reviewer.md", "- 五条：重复代码", "- 五条：重复的代码")
    gen.regenerate_shipped()
    assert any("不逐字相同" in p for p in check.check_dist())


def test_ledger_never_forgets_and_retires_removed_files(tree) -> None:
    plugin, check, gen = tree
    before = json.loads((plugin / "config" / "agent-template-ledger.json").read_text(encoding="utf-8"))
    old_team_member = before["active"]["team-member.md"]
    _edit(plugin / "agents" / "team-member.md", "通用团队成员", "通用成员")
    (plugin / "agents" / "debate-critic.md").unlink()
    assert any("team-member.md 的当前字节没进账本" in p for p in check.check_ledger())
    gen.regenerate_ledger()  # history scan stubbed out: only the committed ledger and current files
    after = json.loads((plugin / "config" / "agent-template-ledger.json").read_text(encoding="utf-8"))
    digest = hashlib.sha256((plugin / "agents" / "team-member.md").read_bytes()).hexdigest()
    assert set(old_team_member) < set(after["active"]["team-member.md"])
    assert digest in after["active"]["team-member.md"]
    assert after["retired"]["debate-critic.md"] == before["active"]["debate-critic.md"]
    assert set(before["retired"]) <= set(after["retired"])
    # Retiring a template also needs its canonical name in the alias table.
    assert [p for p in check.check_ledger() if "debate-critic" in p and "别名表" in p]
    aliases_path = plugin / "config" / "agent-template-aliases.json"
    aliases = json.loads(aliases_path.read_text(encoding="utf-8"))
    aliases["retired"]["debate-critic"] = "debate-critic"
    aliases_path.write_text(json.dumps(aliases, ensure_ascii=False), encoding="utf-8")
    # ...and a shipped template that takes over its work (no longer itself).
    assert [p for p in check.check_ledger() if "debate-critic" in p and "接手模板" in p]
    aliases["successors"]["debate-critic"] = "reviewer"
    aliases_path.write_text(json.dumps(aliases, ensure_ascii=False), encoding="utf-8")
    assert check.check_ledger() == []


def test_retired_name_still_shipped_is_red(tree) -> None:
    plugin, check, _gen = tree
    ledger_path = plugin / "config" / "agent-template-ledger.json"
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    ledger["retired"]["builder.md"] = ledger["active"].pop("builder.md")
    ledger_path.write_text(json.dumps(ledger), encoding="utf-8")
    problems = check.check_ledger()
    assert any("retired 里的 builder.md 仍在" in p for p in problems)
    assert any("builder.md 不在账本 active" in p for p in problems)


def _needs_this_repos_full_history() -> None:
    """Outside CI, skip (saying why) in a clone without full history or release tags; in CI never skip.

    CI's test job clones everything (fetch-depth 0), so there a missing history is a failure.
    Elsewhere it is usually a synced copy of the tree (a remote test machine) or a shallow clone.
    """
    if os.environ.get("CI"):
        return
    shallow = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--is-shallow-repository"],
                             capture_output=True, text=True)
    if shallow.returncode != 0 or shallow.stdout.strip() != "false":
        pytest.skip("not CI, and no full git history here (source archive or shallow clone)")
    tags = subprocess.run(["git", "-C", str(ROOT), "tag", "--list", "v[0-9]*"], capture_output=True, text=True)
    if tags.returncode != 0 or not tags.stdout.strip():
        pytest.skip("not CI, and this clone has no release tags (a synced copy without the full history)")


def test_history_scan_reads_every_version_of_this_repo(capsys) -> None:
    """The generator's git scan finds every version in the real history, and the ledger has them all."""
    _needs_this_repos_full_history()
    versions = _load("gen_agent_templates").history_versions()
    assert versions, capsys.readouterr().out
    ledger = json.loads((ROOT / "plugin" / "config" / "agent-template-ledger.json").read_text(encoding="utf-8"))
    for name, hashes in versions.items():
        group = ledger["active"] if name in ledger["active"] else ledger["retired"]
        assert hashes <= set(group[name]), name


# ---------------------------------------------------------------------------
# I23: this repo's project-level agents
# ---------------------------------------------------------------------------

@pytest.fixture()
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "repo"
    shutil.copytree(ROOT / ".claude" / "agent-slots", root / ".claude" / "agent-slots")
    shutil.copytree(ROOT / ".claude" / "agents", root / ".claude" / "agents")
    i23 = _load("check_project_agents")
    monkeypatch.setattr(i23, "ROOT", root)
    return root, i23


def test_i23_real_project_is_green(project, capsys) -> None:
    _root, i23 = project
    assert i23.main() == 0, capsys.readouterr().out


def test_i23_hand_edit_of_a_composed_agent_is_red(project, capsys) -> None:
    root, i23 = project
    target = root / ".claude" / "agents" / "builder.md"
    target.write_text(target.read_text(encoding="utf-8") + "- 手加的一句。\n", encoding="utf-8")
    assert i23.main() == 1
    assert "与合成结果不同" in capsys.readouterr().out


def test_i23_handwritten_project_agent_is_red(project, capsys) -> None:
    root, i23 = project
    (root / ".claude" / "agents" / "helper.md").write_text("---\nname: helper\n---\nbody\n", encoding="utf-8")
    assert i23.main() == 1
    assert "手写的项目级 agent" in capsys.readouterr().out


def _project_only(root: Path, name: str) -> None:
    (root / ".claude" / "agents" / f"{name}.md").write_text(f"---\nname: {name}\n---\nbody\n", encoding="utf-8")


def test_i23_listed_project_only_agent_is_green(project, capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    """The repository's own development workflow agents (never installed for users) may be hand-written."""
    root, i23 = project
    monkeypatch.setattr(i23, "PROJECT_ONLY", (*i23.PROJECT_ONLY, "release-drill-helper"))
    _project_only(root, "release-drill-helper")
    assert i23.main() == 0, capsys.readouterr().out


def test_i23_project_only_agent_named_as_a_shipped_template_is_red(project, capsys,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    root, i23 = project
    monkeypatch.setattr(i23, "PROJECT_ONLY", (*i23.PROJECT_ONLY, "team-member"))
    _project_only(root, "team-member")
    assert i23.main() == 1
    assert "与随包模板同名" in capsys.readouterr().out


def test_i23_listed_project_only_agent_without_its_file_is_red(project, capsys,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    _root, i23 = project
    monkeypatch.setattr(i23, "PROJECT_ONLY", (*i23.PROJECT_ONLY, "release-drill-helper"))
    assert i23.main() == 1
    assert "release-drill-helper" in capsys.readouterr().out


def test_i23_emptied_fill_directory_is_red(project, capsys) -> None:
    root, i23 = project
    shutil.rmtree(root / ".claude" / "agent-slots")
    assert i23.main() == 1
    assert "没有填充文件" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Review round 1 (Codex L2): byte-exact drift, committed lower bounds, bypasses
# ---------------------------------------------------------------------------

def _git_env(tmp_path: Path) -> dict[str, str]:
    import os

    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    home = tmp_path / "git-home"
    home.mkdir(exist_ok=True)
    env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"), GIT_CONFIG_NOSYSTEM="1")
    return env


@pytest.fixture()
def committed(tree, tmp_path: Path):
    """The scratch tree as a git repository whose HEAD holds the current sources, templates and ledger."""
    plugin, check, gen = tree
    env = _git_env(tmp_path)
    for args in (["init", "-q"], ["add", "-A"],
                 ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base"]):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True, env=env)
    return plugin, check, gen


def test_crlf_drift_of_a_shipped_template_is_red(tree) -> None:
    plugin, check, _gen = tree
    shipped = plugin / "agents" / "researcher.md"
    shipped.write_bytes(shipped.read_bytes().replace(b"\n", b"\r\n"))
    assert any("researcher.md 不等于" in p for p in check.check_dist())


def test_templates_in_subdirectories_of_plugin_agents_are_red(tree) -> None:
    plugin, check, _gen = tree
    nested = plugin / "agents" / "extra" / "builder.md"
    nested.parent.mkdir()
    nested.write_text("---\nname: builder\ndescription: shadow\n---\nbody\n", encoding="utf-8")
    assert any("子目录" in p for p in check.check_dist())


def test_shared_section_cannot_be_split_off_by_a_comment(tree) -> None:
    plugin, check, gen = tree
    _edit(plugin / "agent-templates" / "builder.md", "- 结构：一个模块只负责一件事",
          "<!-- note -->\n- 结构：一个模块只负责一件事")
    _edit(plugin / "agent-templates" / "reviewer.md", "- 结构：一个模块只负责一件事",
          "<!-- note -->\n- 结构：一个模块可以负责几件事")
    gen.regenerate_shipped()
    assert any("不逐字相同" in p for p in check.check_dist())


def test_dropping_a_slot_and_its_registration_together_is_red(committed) -> None:
    plugin, check, gen = committed
    _edit(plugin / "agent-templates" / "builder.md", "<!-- slot:switches -->\n<!-- /slot -->\n", "")
    registry_path = plugin / "agent-templates" / "slots.json"
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    registry["frozen"]["builder"].remove("switches")
    registry_path.write_text(json.dumps(registry), encoding="utf-8")
    gen.regenerate_shipped()
    assert any("已提交" in p and "switches" in p for p in check.check_dist())


def test_ledger_may_not_lose_committed_versions(committed) -> None:
    plugin, check, gen = committed
    ledger_path = plugin / "config" / "agent-template-ledger.json"
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    dropped = ledger["retired"]["engineering-sre.md"]
    ledger["retired"]["engineering-sre.md"] = dropped[-1:]
    ledger_path.write_text(json.dumps(ledger, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    assert any("engineering-sre.md" in p and "已提交" in p for p in check.check_ledger())
    gen.regenerate_ledger()  # shallow clone: history scan stubbed out by the tree fixture
    after = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert set(dropped) <= set(after["retired"]["engineering-sre.md"])
    assert check.check_ledger() == []


def test_ledger_keeps_only_committed_and_current_versions(committed) -> None:
    plugin, check, gen = committed
    ledger_path = plugin / "config" / "agent-template-ledger.json"
    head = set(json.loads(ledger_path.read_text(encoding="utf-8"))["active"]["team-member.md"])
    member = plugin / "agents" / "team-member.md"
    member.write_text(member.read_text(encoding="utf-8") + "- 中间版本。\n", encoding="utf-8")
    gen.regenerate_ledger()
    member.write_text(member.read_text(encoding="utf-8").replace("- 中间版本。\n", "- 最终版本。\n"), encoding="utf-8")
    gen.regenerate_ledger()
    final = hashlib.sha256(member.read_bytes()).hexdigest()
    assert set(json.loads(ledger_path.read_text(encoding="utf-8"))["active"]["team-member.md"]) == head | {final}
    assert check.check_ledger() == []


# ---------------------------------------------------------------------------
# Review round 2 (Codex L2)
# ---------------------------------------------------------------------------

def test_hash_without_space_does_not_cut_the_shared_section(tree) -> None:
    plugin, check, gen = tree
    _edit(plugin / "agent-templates" / "builder.md", "- 结构：一个模块只负责一件事",
          "#无空格\n- 结构：一个模块只负责一件事")
    _edit(plugin / "agent-templates" / "reviewer.md", "- 结构：一个模块只负责一件事",
          "#无空格\n- 结构：一个模块可以负责几件事")
    gen.regenerate_shipped()
    assert any("不逐字相同" in p for p in check.check_dist())


def test_regeneration_restores_a_crlf_shipped_template(tree) -> None:
    plugin, check, gen = tree
    shipped = plugin / "agents" / "builder.md"
    shipped.write_bytes(shipped.read_bytes().replace(b"\n", b"\r\n"))
    assert check.check_dist()
    gen.regenerate_shipped()
    assert b"\r" not in shipped.read_bytes()
    assert check.check_dist() == []


def _commit_all_but(tmp_path: Path, *excluded: str) -> None:
    env = _git_env(tmp_path)
    for args in (["init", "-q"], ["add", "-A"], ["rm", "-q", "--cached", *excluded],
                 ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base"]):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True, env=env)


def test_first_ledger_in_a_shallow_clone_is_refused(tree, tmp_path: Path, monkeypatch, capsys) -> None:
    plugin, _check, gen = tree
    _commit_all_but(tmp_path, "plugin/config/agent-template-ledger.json")
    monkeypatch.setattr(gen, "history_versions", lambda: None)  # shallow: no history to scan
    ledger = plugin / "config" / "agent-template-ledger.json"
    before = ledger.read_bytes()
    assert gen.main() == 1
    assert "完整克隆" in capsys.readouterr().out
    assert ledger.read_bytes() == before


def test_slots_not_yet_committed_are_the_first_batch(tree, tmp_path: Path) -> None:
    plugin, check, gen = tree
    _commit_all_but(tmp_path, "plugin/agent-templates/slots.json")
    _edit(plugin / "agent-templates" / "builder.md", "<!-- slot:switches -->\n<!-- /slot -->\n", "")
    registry_path = plugin / "agent-templates" / "slots.json"
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    registry["frozen"]["builder"].remove("switches")
    registry_path.write_text(json.dumps(registry), encoding="utf-8")
    gen.regenerate_shipped()
    assert check.check_dist() == []


def test_heading_inside_a_fence_does_not_cut_the_shared_section(tree) -> None:
    plugin, check, gen = tree
    fenced = "```\n## 示例\n```\n"
    _edit(plugin / "agent-templates" / "builder.md", "- 结构：一个模块只负责一件事",
          fenced + "- 结构：一个模块只负责一件事")
    _edit(plugin / "agent-templates" / "reviewer.md", "- 结构：一个模块只负责一件事",
          fenced + "- 结构：一个模块可以负责几件事")
    gen.regenerate_shipped()
    assert any("不逐字相同" in p for p in check.check_dist())


def test_ledger_retired_names_all_have_an_alias_entry(tree) -> None:
    plugin, check, _gen = tree
    aliases_path = plugin / "config" / "agent-template-aliases.json"
    aliases = json.loads(aliases_path.read_text(encoding="utf-8"))
    del aliases["retired"]["engineering-sre"]
    aliases_path.write_text(json.dumps(aliases, ensure_ascii=False), encoding="utf-8")
    assert any("engineering-sre" in p and "别名表" in p for p in check.check_ledger())


@pytest.mark.parametrize(("edit", "said"), [
    (lambda table: table.pop("engineering-sre"), "没有接手模板"),
    (lambda table: table.update({"engineering-sre": "sre"}), "不在 plugin/agents"),
    (lambda table: table.update({"builder": "reviewer"}), "须由它自己接手"),
    (lambda table: table.update({"never-shipped": "builder"}), "不是账本里的模板"),
], ids=["retired-without-successor", "successor-not-shipped", "shipped-not-itself", "unknown-name"])
def test_the_successor_table_covers_every_retired_template_with_a_shipped_one(tree, edit, said) -> None:
    plugin, check, _gen = tree
    aliases_path = plugin / "config" / "agent-template-aliases.json"
    aliases = json.loads(aliases_path.read_text(encoding="utf-8"))
    edit(aliases["successors"])
    aliases_path.write_text(json.dumps(aliases, ensure_ascii=False), encoding="utf-8")
    assert any(said in p for p in check.check_ledger()), check.check_ledger()


def test_emptying_the_retired_group_is_red_even_without_a_committed_ledger(tree) -> None:
    plugin, check, _gen = tree
    ledger_path = plugin / "config" / "agent-template-ledger.json"
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    ledger["retired"] = {}
    ledger_path.write_text(json.dumps(ledger), encoding="utf-8")
    assert any("engineering-sre" in p and "退役" in p for p in check.check_ledger())


def test_a_source_archive_inside_another_git_tree_keeps_its_ledger(tmp_path, monkeypatch) -> None:
    """Extracted under someone else's repository: that repository's history is not ours."""
    outer = tmp_path / "outer"
    pkg = outer / "vendor" / "ai-team-os"
    plugin = pkg / "plugin"
    for part in ("agent-templates", "agents", "config"):
        shutil.copytree(ROOT / "plugin" / part, plugin / part)
    shutil.copytree(ROOT / "plugin" / "harness" / "codex" / "agents", plugin / "harness" / "codex" / "agents")
    env = _git_env(tmp_path)
    (outer / "README").write_text("someone else's repo\n", encoding="utf-8")
    for args in (["init", "-q"], ["add", "README"],
                 ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "theirs"]):
        subprocess.run(["git", "-C", str(outer), *args], check=True, capture_output=True, env=env)
    check, gen = _load("check_agent_templates"), _load("gen_agent_templates")
    for module in (check, gen):
        monkeypatch.setattr(module, "ROOT", pkg)
        _redirect_ledgers(monkeypatch, module, plugin)
    monkeypatch.setattr(check, "ALIASES", plugin / "config" / "agent-template-aliases.json")
    before = json.loads((plugin / "config" / "agent-template-ledger.json").read_text(encoding="utf-8"))
    assert gen.history_versions() is None
    assert gen.main() == 0
    after = json.loads((plugin / "config" / "agent-template-ledger.json").read_text(encoding="utf-8"))
    assert after["retired"] == before["retired"]
    assert check.check_ledger() == []


# ---------------------------------------------------------------------------
# Review round 5 (Codex L2): every released version is a lower bound
# ---------------------------------------------------------------------------

V1171 = ROOT / "tests" / "fixtures" / "agent-templates-v1.17.1"


@pytest.fixture()
def released(tree, tmp_path: Path):
    """The scratch tree as a repo with a v1.17.1 tag (the 25 templates that release shipped) and,
    on top, the current templates; the ledger is not committed yet (the first ledger)."""
    plugin, check, gen = tree
    env = _git_env(tmp_path)

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True, env=env)

    current = tmp_path / "current-agents"
    shutil.move(plugin / "agents", current)
    shutil.copytree(V1171, plugin / "agents", ignore=shutil.ignore_patterns("README.txt"))
    git("init", "-q")
    git("add", "plugin/agents")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "v1.17.1")
    git("tag", "v1.17.1")
    shutil.rmtree(plugin / "agents")
    shutil.move(current, plugin / "agents")
    git("add", "-A")
    git("rm", "-q", "--cached", "plugin/config/agent-template-ledger.json")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "templates v2")
    return plugin, check, gen


def _drop_version(ledger_path: Path, name: str, digest: str) -> None:
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    group = "active" if name in ledger["active"] else "retired"
    ledger[group][name] = [h for h in ledger[group][name] if h != digest]
    assert ledger[group][name], "the test drops one version, not the whole file"
    ledger_path.write_text(json.dumps(ledger, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def test_a_first_ledger_missing_a_released_version_is_red(released, tmp_path: Path, monkeypatch) -> None:
    """Without a committed ledger only the release tags can tell the SRE template's v1.17.1 bytes are gone."""
    plugin, check, gen = released
    assert check.check_ledger() == []
    ledger_path = plugin / "config" / "agent-template-ledger.json"
    sre = hashlib.sha256((V1171 / "engineering-sre.md").read_bytes()).hexdigest()
    _drop_version(ledger_path, "engineering-sre.md", sre)
    problems = check.check_ledger()
    assert any("v1.17.1" in p and "engineering-sre.md" in p and sre[:12] in p for p in problems), problems

    fresh = _load("gen_agent_templates")  # the real history scan, aimed at the scratch repo
    monkeypatch.setattr(fresh, "ROOT", tmp_path)
    monkeypatch.setattr(gen, "history_versions", fresh.history_versions)
    gen.regenerate_ledger()
    assert sre in json.loads(ledger_path.read_text(encoding="utf-8"))["retired"]["engineering-sre.md"]
    # (This scratch history starts at v1.17.1, so names renamed before it are not checked here.)
    assert check.release_lower_bound(check.ledgers.load(ledger_path), check.released_versions(tmp_path)) == []


def test_every_release_tag_of_this_repo_is_in_the_ledger() -> None:
    """The real ledger against the real tags (CI's test job clones with tags)."""
    _needs_this_repos_full_history()
    check = _load("check_agent_templates")
    released = check.released_versions(ROOT)
    assert released is not None and released.tags and released.unreadable == {}
    ledger = check.ledgers.load(ROOT / "plugin" / "config" / "agent-template-ledger.json")
    assert check.release_lower_bound(ledger, released) == []


# ---------------------------------------------------------------------------
# I23 with a .codex folder: the Codex role files are checked the same way
# ---------------------------------------------------------------------------

@pytest.fixture()
def codex_project(project, monkeypatch):
    """The I23 project with a .codex folder and its composed role files."""
    from aiteam.services import agent_compose

    root, i23 = project
    (root / ".codex").mkdir()
    agent_compose.write_project_plan(agent_compose.plan_project(root, ROOT / "plugin" / "agent-templates"))
    return root, i23


def test_i23_with_codex_role_files_is_green(codex_project, capsys) -> None:
    root, i23 = codex_project
    assert sorted(p.name for p in (root / ".codex" / "agents").glob("*.toml"))
    assert i23.main() == 0
    assert ".claude/agents 与 .codex/agents 恰为其合成结果" in capsys.readouterr().out


def test_i23_handwritten_codex_role_is_red(codex_project, capsys) -> None:
    root, i23 = codex_project
    (root / ".codex" / "agents" / "helper.toml").write_text('name = "helper"\n', encoding="utf-8")
    assert i23.main() == 1
    assert ".codex/agents/helper.toml" in capsys.readouterr().out


def test_i23_codex_folder_without_its_role_files_is_red(codex_project, capsys) -> None:
    root, i23 = codex_project
    (root / ".codex" / "agents" / "builder.toml").unlink()
    assert i23.main() == 1
    assert ".codex/agents/builder.toml" in capsys.readouterr().out


def test_i23_duplicate_codex_role_name_is_red(codex_project, capsys) -> None:
    root, i23 = codex_project
    nested = root / ".codex" / "agents" / "extra" / "copy.toml"
    nested.parent.mkdir()
    nested.write_text('name = "builder"\n', encoding="utf-8")
    assert i23.main() == 1
    out = capsys.readouterr().out
    assert "copy.toml" in out


def test_a_release_tag_that_cannot_be_read_is_red_not_skipped(released, monkeypatch) -> None:
    """One unreadable tag must not silently drop every release's evidence (review round 6)."""
    _plugin, check, _gen = released
    real_git = check.git

    def git(root, *args, **kwargs):
        if args[:2] == ("ls-tree", "v1.17.1"):
            raise subprocess.CalledProcessError(128, ["git", *args], stderr=b"fatal: bad object")
        return real_git(root, *args, **kwargs)

    monkeypatch.setattr(check, "git", git)
    problems = check.check_ledger()
    assert any("v1.17.1" in p and "读不出" in p for p in problems), problems

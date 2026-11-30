"""Agent template composition (aiteam.services.agent_compose) and ``aiteam agents compose``.

The project-facing cases drive the real CLI in a scratch project against a scratch
copy of the shipped template sources, then read the written files back: what a
user's project gets is what is on disk after the command, not what a function
returned. The shipped-template case reads the real repository.
"""

from __future__ import annotations

import difflib
import json
import shutil
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from aiteam.cli.app import app
from aiteam.services import agent_compose as ac
from aiteam.services.agent_template_registry import (
    PLUGIN_AGENT_TEMPLATES_DIR,
    PLUGIN_AGENTS_DIR,
    collect_templates,
    parse_template,
)

runner = CliRunner()


@pytest.fixture()
def templates(tmp_path: Path) -> Path:
    """A scratch copy of the shipped template sources and slot registry."""
    target = tmp_path / "agent-templates"
    shutil.copytree(PLUGIN_AGENT_TEMPLATES_DIR, target)
    return target


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    (root / ".claude" / "agent-slots").mkdir(parents=True)
    return root


def _fill(project: Path, name: str, body: str, frontmatter: str = "") -> Path:
    path = project / ".claude" / "agent-slots" / f"{name}.md"
    path.write_text(f"---\ntemplate: {name}\n{frontmatter}---\n\n{body}", encoding="utf-8")
    return path


def _compose(project: Path, templates: Path, *extra: str):
    return runner.invoke(app, ["agents", "compose", "--project", str(project),
                               "--templates", str(templates), *extra])


def _source(templates: Path, name: str) -> ac.TemplateSource:
    path = templates / f"{name}.md"
    return ac.parse_template_source(path.read_text(encoding="utf-8"), origin=path.name, expected_name=name)


def _without_header(text: str) -> list[str]:
    return [line for line in text.splitlines() if not line.startswith("# ")]


# ---------------------------------------------------------------------------
# The shipped templates
# ---------------------------------------------------------------------------

def test_shipped_templates_are_the_default_composition() -> None:
    sources, _registry = ac.load_templates(PLUGIN_AGENT_TEMPLATES_DIR)
    assert set(sources) == {"builder", "reviewer", "researcher", "architect"}
    for name, source in sources.items():
        shipped = (PLUGIN_AGENTS_DIR / f"{name}.md").read_text(encoding="utf-8")
        assert shipped == ac.compose(source), name
        assert "<!--" not in shipped, f"{name}: a slot marker leaked into the shipped template"
        meta = parse_template(PLUGIN_AGENTS_DIR / f"{name}.md")
        assert meta and meta["name"] == name and "isolation" not in meta


def test_template_slot_ids_match_the_frozen_registry() -> None:
    sources, registry = ac.load_templates(PLUGIN_AGENT_TEMPLATES_DIR)
    assert {name: s.slot_ids for name, s in sources.items()} == {
        name: list(ids) for name, ids in registry.frozen.items()}


# ---------------------------------------------------------------------------
# Composing a project
# ---------------------------------------------------------------------------

def test_compose_writes_project_version_and_check_reads_it_back(project: Path, templates: Path) -> None:
    _fill(project, "builder", "## commit\n- 不提交。\n")
    result = _compose(project, templates)
    assert result.exit_code == 0, result.output
    written = project / ".claude" / "agents" / "builder.md"
    text = written.read_text(encoding="utf-8")
    assert ac.is_generated(text)
    assert text.splitlines()[1] == ("# 生成文件，勿手改：改 .claude/agent-slots/builder.md "
                                    "后运行 aiteam agents compose。")
    # The production catalogue resolves it as the project's builder (YAML comments and all).
    templates_found, _sources = collect_templates(str(project))
    builder = next(t for t in templates_found if t["name"] == "builder")
    assert builder["source"] == "project"
    check = _compose(project, templates, "--check")
    assert check.exit_code == 0, check.output


def test_same_inputs_give_identical_bytes(project: Path, templates: Path) -> None:
    _fill(project, "builder", "## brief\n本项目不提交。\n\n## rules\n- 规则一。\n")
    _fill(project, "reviewer", "## checks\n- 必查一。\n")
    assert _compose(project, templates).exit_code == 0
    first = {p.name: p.read_bytes() for p in (project / ".claude" / "agents").glob("*.md")}
    for path in (project / ".claude" / "agents").glob("*.md"):
        path.unlink()
    assert _compose(project, templates).exit_code == 0
    second = {p.name: p.read_bytes() for p in (project / ".claude" / "agents").glob("*.md")}
    assert first == second and set(first) == {"builder.md", "reviewer.md"}


def test_filled_slot_replaces_only_its_own_default(templates: Path) -> None:
    source = _source(templates, "builder")
    fill = ac.parse_fill("---\ntemplate: builder\n---\n\n## commit\n- 不提交。\n- 草稿写到指定位置。\n",
                         origin="builder.md")
    default, filled = ac.compose(source).splitlines(), _without_header(ac.compose(source, fill, fill_path="x"))
    changes = [op for op in difflib.SequenceMatcher(a=default, b=filled).get_opcodes() if op[0] != "equal"]
    assert len(changes) == 1, changes
    tag, a0, a1, b0, b1 = changes[0]
    assert tag == "replace"
    assert tuple(default[a0:a1]) == source.slots["commit"].default
    assert filled[b0:b1] == ["- 不提交。", "- 草稿写到指定位置。"]


def test_titled_slot_appears_with_its_heading_only_when_filled(templates: Path) -> None:
    source = _source(templates, "builder")
    default = ac.compose(source)
    assert "### 项目规则" not in default and "\n\n\n" not in default
    fill = ac.parse_fill("---\ntemplate: builder\n---\n\n## rules\n- 规则一。\n", origin="builder.md")
    filled = _without_header(ac.compose(source, fill, fill_path="x"))
    changes = [op for op in difflib.SequenceMatcher(a=default.splitlines(), b=filled).get_opcodes()
               if op[0] != "equal"]
    assert [(op[0], filled[op[3]:op[4]]) for op in changes] == [("insert", ["### 项目规则", "- 规则一。", ""])]


def test_brief_and_fields_change_only_the_frontmatter(templates: Path) -> None:
    source = _source(templates, "reviewer")
    brief = "注意: 一批只点一人跑全量 #全量"  # a colon and a hash: must stay valid YAML
    fill = ac.parse_fill(f"---\ntemplate: reviewer\nmodel: sonnet\neffort: xhigh\n---\n\n## brief\n{brief}\n",
                         origin="reviewer.md")
    out = ac.compose(source, fill, fill_path="x")
    base = yaml.safe_load("\n".join(source.frontmatter))
    meta = yaml.safe_load(out.split("---\n")[1])
    assert meta["description"] == base["description"] + brief
    assert (meta["model"], meta["effort"], meta["name"]) == ("sonnet", "xhigh", "reviewer")
    assert meta["disallowedTools"] == base["disallowedTools"]
    assert out.split("---\n", 2)[2] == ac.compose(source).split("---\n", 2)[2]


@pytest.mark.parametrize("body, frontmatter, message", [
    ("## nonexistent\n- x\n", "", "没有槽位 `nonexistent`"),
    ("## commit\n\n", "", "槽位 `commit` 是空的"),
    ("## commit\n- x\n### 子标题\n- y\n", "", "不能有 ### 标题"),
    ("# 大标题\n## commit\n- x\n", "", "不能有 # 标题"),
    ("前言\n## commit\n- x\n", "", "之前不能有内容"),
    ("## commit\n- x\n## commit\n- y\n", "", "写了两次"),
    ("## Commit Rules\n- x\n", "", "须是槽位 id"),
    ("## brief\n第一行\n第二行\n", "", "只能写一行"),
    ("## commit\n- x\n", "name: my-builder\n", "不能写 `name`"),
    ("## commit\n- x\n", "disallowedTools: []\n", "不能写 `disallowedTools`"),
    ("## commit\n- x\n", "model: opus here\n", "须是单个词"),
    ("## commit\n<!-- slot:commit -->\n- x\n", "", "不能出现槽位标记"),
], ids=["unknown-slot", "empty-slot", "h3-in-slot", "h1", "text-before-heading", "duplicate",
        "heading-not-an-id", "multi-line-brief", "rename", "tool-restrictions", "bad-field-value",
        "marker-in-content"])
def test_invalid_fill_is_refused_and_nothing_is_written(project: Path, templates: Path,
                                                         body: str, frontmatter: str, message: str) -> None:
    _fill(project, "builder", body, frontmatter)
    result = _compose(project, templates)
    assert result.exit_code == 1
    assert message in result.output, result.output
    assert not (project / ".claude" / "agents").exists()


def test_heading_inside_code_fence_is_content(project: Path, templates: Path) -> None:
    _fill(project, "builder", "## verify\n- 跑：\n\n```bash\n# a shell comment\nmake test\n```\n")
    assert _compose(project, templates).exit_code == 0
    assert "# a shell comment" in (project / ".claude" / "agents" / "builder.md").read_text(encoding="utf-8")


def test_handwritten_target_is_never_overwritten(project: Path, templates: Path) -> None:
    target = project / ".claude" / "agents" / "builder.md"
    target.parent.mkdir(parents=True)
    target.write_text("---\nname: builder\ndescription: mine\n---\nMy own builder.\n", encoding="utf-8")
    before = target.read_bytes()
    _fill(project, "builder", "## commit\n- x\n")
    for extra in ((), ("--check",)):
        result = _compose(project, templates, *extra)
        assert result.exit_code == 1 and "手写文件" in result.output, result.output
    assert target.read_bytes() == before


def test_handwritten_file_with_the_same_name_elsewhere_is_refused(project: Path, templates: Path) -> None:
    other = project / ".claude" / "agents" / "team" / "my-builder.md"
    other.parent.mkdir(parents=True)
    other.write_text("---\nname: builder\ndescription: mine\n---\nbody\n", encoding="utf-8")
    _fill(project, "builder", "## commit\n- x\n")
    result = _compose(project, templates)
    assert result.exit_code == 1 and "同名" in result.output, result.output


def test_fill_file_name_must_match_its_template(project: Path, templates: Path) -> None:
    path = project / ".claude" / "agent-slots" / "my-builder.md"
    path.write_text("---\ntemplate: builder\n---\n\n## commit\n- x\n", encoding="utf-8")
    result = _compose(project, templates)
    assert result.exit_code == 1 and "文件名须与 template" in result.output, result.output


def test_check_turns_red_when_the_template_text_changes(project: Path, templates: Path) -> None:
    _fill(project, "builder", "## commit\n- 不提交。\n")
    assert _compose(project, templates).exit_code == 0
    source = templates / "builder.md"
    source.write_text(source.read_text(encoding="utf-8").replace("不加特判", "不加特殊判断"), encoding="utf-8")
    stale = _compose(project, templates, "--check")
    assert stale.exit_code == 1 and "与合成结果不同" in stale.output, stale.output
    assert _compose(project, templates).exit_code == 0
    text = (project / ".claude" / "agents" / "builder.md").read_text(encoding="utf-8")
    assert "不加特殊判断" in text and "- 不提交。" in text
    assert _compose(project, templates, "--check").exit_code == 0


def test_check_turns_red_on_a_hand_edit(project: Path, templates: Path) -> None:
    _fill(project, "builder", "## commit\n- 不提交。\n")
    assert _compose(project, templates).exit_code == 0
    target = project / ".claude" / "agents" / "builder.md"
    target.write_text(target.read_text(encoding="utf-8") + "- 手加的一句。\n", encoding="utf-8")
    assert _compose(project, templates, "--check").exit_code == 1


def test_removed_fill_takes_its_generated_file_with_it(project: Path, templates: Path) -> None:
    fill = _fill(project, "builder", "## commit\n- x\n")
    mine = project / ".claude" / "agents" / "mine.md"
    assert _compose(project, templates).exit_code == 0
    mine.write_text("---\nname: mine\n---\nmy agent\n", encoding="utf-8")
    fill.unlink()
    assert _compose(project, templates, "--check").exit_code == 1
    assert _compose(project, templates).exit_code == 0
    assert not (project / ".claude" / "agents" / "builder.md").exists()
    assert mine.read_text(encoding="utf-8") == "---\nname: mine\n---\nmy agent\n"


def test_renamed_slot_is_reported_and_fixed_on_request(project: Path, templates: Path) -> None:
    registry = json.loads((templates / "slots.json").read_text(encoding="utf-8"))
    registry["aliases"] = {"builder": {"delivery": "commit"}}
    (templates / "slots.json").write_text(json.dumps(registry), encoding="utf-8")
    fill = _fill(project, "builder", "## delivery\n- 不提交。\n")
    refused = _compose(project, templates)
    assert refused.exit_code == 1 and "已改名为 `commit`" in refused.output, refused.output
    fixed = _compose(project, templates, "--write-renames")
    assert fixed.exit_code == 0, fixed.output
    assert "## commit\n" in fill.read_text(encoding="utf-8")
    assert "- 不提交。" in (project / ".claude" / "agents" / "builder.md").read_text(encoding="utf-8")


def test_project_without_fills_has_nothing_to_compose(project: Path, templates: Path) -> None:
    result = _compose(project, templates, "--check")
    assert result.exit_code == 0 and "0 份" in result.output, result.output


# ---------------------------------------------------------------------------
# Template source parsing
# ---------------------------------------------------------------------------

_HEAD = "---\nname: t\ndescription: d\nmodel: opus\n---\n"


@pytest.mark.parametrize("body, message", [
    ("<!-- slot:a -->\nx\n", "没有闭合"),
    ("<!-- slot:a -->\n<!-- slot:b -->\n<!-- /slot -->\n<!-- /slot -->\n", "不能嵌套"),
    ("<!-- slot:a -->\n<!-- /slot -->\n<!-- slot:a -->\n<!-- /slot -->\n", "重复"),
    ("<!-- /slot -->\n", "多出的"),
    ("<!-- slot:a title=x -->\n<!-- /slot -->\n", "认不出"),
    ("<!-- slot:brief -->\n<!-- /slot -->\n", "重复"),
], ids=["unclosed", "nested", "duplicate", "stray-close", "bad-attribute", "brief-is-implicit"])
def test_template_source_errors(body: str, message: str) -> None:
    with pytest.raises(ac.ComposeError) as caught:
        ac.parse_template_source(_HEAD + body, origin="t.md", expected_name="t")
    assert message in str(caught.value)


def test_template_name_must_match_file() -> None:
    with pytest.raises(ac.ComposeError, match="不一致"):
        ac.parse_template_source(_HEAD, origin="u.md", expected_name="u")


# ---------------------------------------------------------------------------
# Review round 1 (Codex L2): ownership, strict parsing, byte-exact drift
# ---------------------------------------------------------------------------

_MARKER = f"# aiteam-compose template={'0' * 64} slots={'1' * 64}"


def test_marker_in_the_body_does_not_make_a_handwritten_target_ours(project: Path, templates: Path) -> None:
    target = project / ".claude" / "agents" / "builder.md"
    target.parent.mkdir(parents=True)
    target.write_text(f"---\nname: builder\n---\n{_MARKER}\nMy own builder.\n", encoding="utf-8")
    before = target.read_bytes()
    _fill(project, "builder", "## commit\n- x\n")
    result = _compose(project, templates)
    assert result.exit_code == 1 and "手写文件" in result.output, result.output
    assert target.read_bytes() == before


def test_marker_in_the_body_does_not_make_a_handwritten_file_an_orphan(project: Path, templates: Path) -> None:
    mine = project / ".claude" / "agents" / "mine.md"
    mine.parent.mkdir(parents=True)
    mine.write_text(f"---\nname: mine\n---\n{_MARKER}\nmy agent\n", encoding="utf-8")
    before = mine.read_bytes()
    assert _compose(project, templates).exit_code == 0
    assert mine.read_bytes() == before


def test_ownership_is_checked_again_right_before_writing_and_deleting(project: Path, templates: Path) -> None:
    fill = _fill(project, "builder", "## commit\n- x\n")
    assert _compose(project, templates).exit_code == 0
    _fill(project, "reviewer", "## checks\n- y\n")
    plan = ac.plan_project(project, templates)
    builder = project / ".claude" / "agents" / "builder.md"
    builder.write_text("---\nname: builder\n---\nhand-written after planning\n", encoding="utf-8")
    with pytest.raises(ac.ComposeError, match="手写"):
        ac.write_project_plan(plan)
    assert builder.read_text(encoding="utf-8") == "---\nname: builder\n---\nhand-written after planning\n"
    assert not (project / ".claude" / "agents" / "reviewer.md").exists(), "nothing written once one target is not ours"
    builder.unlink()
    assert _compose(project, templates).exit_code == 0
    fill.unlink()
    plan = ac.plan_project(project, templates)
    assert plan.orphans == [builder]
    builder.write_text("---\nname: builder\n---\nmine now\n", encoding="utf-8")
    with pytest.raises(ac.ComposeError, match="手写"):
        ac.write_project_plan(plan)
    assert builder.read_text(encoding="utf-8") == "---\nname: builder\n---\nmine now\n"


@pytest.mark.parametrize("frontmatter, body, message", [
    ("model: opus\nmodel: sonnet\n", "## commit\n- x\n", "重复的键"),
    ("", "## commit\n- x\n  ## verify\n- y\n", "标题不能缩进"),
    ("", "## verify\n```bash\nmake test\n## nonexistent\n", "代码围栏没有闭合"),
    ("", "## verify\n````\n```\n## nonexistent\n", "代码围栏没有闭合"),
], ids=["duplicate-key", "indented-heading", "unclosed-fence", "shorter-fence-does-not-close"])
def test_ambiguous_fill_is_refused(project: Path, templates: Path, frontmatter: str, body: str, message: str) -> None:
    _fill(project, "builder", body, frontmatter)
    result = _compose(project, templates)
    assert result.exit_code == 1 and message in result.output, result.output
    assert not (project / ".claude" / "agents").exists()


def test_duplicate_key_in_a_template_source_is_refused() -> None:
    with pytest.raises(ac.ComposeError, match="重复的键"):
        ac.parse_template_source("---\nname: t\nname: u\ndescription: d\n---\n", origin="t.md")


def test_quoted_field_value_stays_a_string(project: Path, templates: Path) -> None:
    _fill(project, "builder", "## commit\n- x\n", 'color: "yes"\neffort: "on"\n')
    assert _compose(project, templates).exit_code == 0
    meta = parse_template(project / ".claude" / "agents" / "builder.md")
    assert (meta["color"], meta["effort"]) == ("yes", "on")


def test_brief_with_a_fence_line_lookalike_keeps_the_metadata_whole(project: Path, templates: Path) -> None:
    _fill(project, "reviewer", "## brief\n一批只点一人跑全量 --- 其余只跑相关测试\n")
    assert _compose(project, templates).exit_code == 0
    meta = parse_template(project / ".claude" / "agents" / "reviewer.md")
    assert meta["description"].endswith("一批只点一人跑全量 --- 其余只跑相关测试")
    assert meta["disallowedTools"] and meta["model"] == "opus"


def test_registry_drops_a_template_with_duplicate_keys(tmp_path: Path) -> None:
    path = tmp_path / "dup.md"
    path.write_text("---\nname: dup\nname: other\ndescription: d\n---\nbody\n", encoding="utf-8")
    assert parse_template(path) is None


def test_a_crlf_fill_composes_like_an_lf_one(project: Path, templates: Path, tmp_path: Path) -> None:
    """Review round 11: a fill checked out with CRLF (Windows, core.autocrlf) is the same fill."""
    path = project / ".claude" / "agent-slots" / "builder.md"
    path.write_bytes(b"---\r\ntemplate: builder\r\n---\r\n\r\n## commit\r\n- x\r\n")
    assert _compose(project, templates).exit_code == 0
    crlf_output = (project / ".claude" / "agents" / "builder.md").read_bytes()
    other = tmp_path / "lf-project"
    (other / ".claude" / "agent-slots").mkdir(parents=True)
    _fill(other, "builder", "## commit\n- x\n")
    assert _compose(other, templates).exit_code == 0
    assert crlf_output == (other / ".claude" / "agents" / "builder.md").read_bytes(), "same text, same hashes"
    assert b"\r" not in crlf_output, "a new file is written with LF"


def test_a_crlf_target_keeps_crlf_and_only_mixed_endings_are_drift(project: Path, templates: Path) -> None:
    _fill(project, "builder", "## commit\n- x\n")
    assert _compose(project, templates).exit_code == 0
    target = project / ".claude" / "agents" / "builder.md"
    lf = target.read_bytes()
    target.write_bytes(lf.replace(b"\n", b"\r\n"))  # a CRLF checkout of the composed file
    assert _compose(project, templates, "--check").exit_code == 0
    assert _compose(project, templates).exit_code == 0 and target.read_bytes() == lf.replace(b"\n", b"\r\n")
    target.write_bytes(lf.replace(b"\n", b"\r\n", 3))  # mixed: not what compose would write
    assert _compose(project, templates, "--check").exit_code == 1


def test_templates_checked_out_with_crlf_compose_and_are_not_behind(project: Path, templates: Path) -> None:
    """Review round 11: core.autocrlf=true turns every template source into CRLF; nothing else changes."""
    _fill(project, "builder", "## commit\n- x\n")
    assert _compose(project, templates).exit_code == 0
    lf_output = (project / ".claude" / "agents" / "builder.md").read_bytes()
    for source in templates.glob("*.md"):
        source.write_bytes(source.read_bytes().replace(b"\n", b"\r\n"))
    result = _compose(project, templates, "--check")
    assert result.exit_code == 0, result.output
    assert ac.stale_compositions(project / ".claude" / "agents", templates) == []
    (project / ".claude" / "agents" / "builder.md").unlink()
    assert _compose(project, templates).exit_code == 0
    assert (project / ".claude" / "agents" / "builder.md").read_bytes() == lf_output


def test_a_renamed_slot_keeps_the_fill_s_own_line_endings(project: Path, templates: Path) -> None:
    registry_path = templates / "slots.json"
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    registry.setdefault("aliases", {}).setdefault("builder", {})["old-commit"] = "commit"
    registry_path.write_text(json.dumps(registry, ensure_ascii=False), encoding="utf-8")
    path = project / ".claude" / "agent-slots" / "builder.md"
    path.write_bytes(b"---\r\ntemplate: builder\r\n---\r\n\r\n## old-commit\r\n- x\r\n")
    assert _compose(project, templates, "--write-renames").exit_code == 0
    assert path.read_bytes() == b"---\r\ntemplate: builder\r\n---\r\n\r\n## commit\r\n- x\r\n"


# ---------------------------------------------------------------------------
# Review round 2 (Codex L2)
# ---------------------------------------------------------------------------

def test_each_write_rechecks_ownership_of_its_own_target(project: Path, templates: Path, monkeypatch) -> None:
    """The second target turns hand-written while the first is being written: it is not overwritten."""
    import pathlib

    _fill(project, "builder", "## commit\n- x\n")
    _fill(project, "reviewer", "## checks\n- y\n")
    plan = ac.plan_project(project, templates)
    reviewer = project / ".claude" / "agents" / "reviewer.md"
    original = ac.managed_paths.write_bytes  # the one place compose writes through

    def write_and_swap(root, target, data, **options):
        original(root, target, data, **options)
        if target.name == "builder.md" and not reviewer.exists():
            pathlib.Path.write_bytes(reviewer, b"---\nname: reviewer\n---\nmine, written meanwhile\n")

    monkeypatch.setattr(ac.managed_paths, "write_bytes", write_and_swap)
    with pytest.raises(ac.ComposeError, match="reviewer.md"):
        ac.write_project_plan(plan)
    assert reviewer.read_bytes() == b"---\nname: reviewer\n---\nmine, written meanwhile\n"


def test_each_delete_rechecks_ownership_of_its_own_orphan(project: Path, templates: Path, monkeypatch) -> None:
    import pathlib

    _fill(project, "builder", "## commit\n- x\n")
    reviewer_fill = _fill(project, "reviewer", "## checks\n- y\n")
    assert _compose(project, templates).exit_code == 0
    reviewer_fill.unlink()
    _fill(project, "builder", "## commit\n- changed\n")
    plan = ac.plan_project(project, templates)
    reviewer = project / ".claude" / "agents" / "reviewer.md"
    assert plan.orphans == [reviewer]
    original = ac.managed_paths.write_bytes  # the one place compose writes through

    def write_and_swap(root, target, data, **options):
        original(root, target, data, **options)
        if target.name == "builder.md":
            pathlib.Path.write_bytes(reviewer, b"---\nname: reviewer\n---\nmine now\n")

    monkeypatch.setattr(ac.managed_paths, "write_bytes", write_and_swap)
    with pytest.raises(ac.ComposeError, match="reviewer.md"):
        ac.write_project_plan(plan)
    assert reviewer.read_bytes() == b"---\nname: reviewer\n---\nmine now\n"


def test_backticks_indented_four_spaces_are_not_a_fence(project: Path, templates: Path) -> None:
    _fill(project, "builder", "## verify\n- x\n\n    ```\n## nonexistent\n- y\n    ```\n")
    result = _compose(project, templates)
    assert result.exit_code == 1 and "没有槽位 `nonexistent`" in result.output, result.output


def test_hash_without_space_is_text_not_a_heading(project: Path, templates: Path) -> None:
    _fill(project, "builder", "## verify\n#无空格的一行\n- x\n")
    assert _compose(project, templates).exit_code == 0
    assert "#无空格的一行\n- x" in (project / ".claude" / "agents" / "builder.md").read_text(encoding="utf-8")


def test_renaming_rechecks_the_fill_right_before_writing_it(project: Path, templates: Path) -> None:
    """A fill edited after planning is not overwritten by the planned heading rename."""
    registry = json.loads((templates / "slots.json").read_text(encoding="utf-8"))
    registry["aliases"] = {"builder": {"delivery": "commit"}}
    (templates / "slots.json").write_text(json.dumps(registry), encoding="utf-8")
    fill = _fill(project, "builder", "## delivery\n- 不提交。\n")
    plan = ac.plan_project(project, templates, apply_renames=True)
    assert fill in plan.renames
    edited = "---\ntemplate: builder\n---\n\n## delivery\n- 不提交，草稿另放。\n"
    fill.write_text(edited, encoding="utf-8")
    with pytest.raises(ac.ComposeError, match="builder.md"):
        ac.write_project_plan(plan)
    assert fill.read_text(encoding="utf-8") == edited


# ---------------------------------------------------------------------------
# Batch 3: where compose finds the template sources (design §12 item 7)
# ---------------------------------------------------------------------------

def _plugin_copy(tmp_path: Path, marker: str) -> Path:
    """A shipped plugin folder whose builder source carries ``marker`` in its fixed text."""
    root = tmp_path / "plugin-root"
    shutil.copytree(PLUGIN_AGENT_TEMPLATES_DIR, root / "agent-templates")
    (root / ".claude-plugin").mkdir()
    (root / ".claude-plugin" / "plugin.json").write_text('{"name": "ai-team-os"}', encoding="utf-8")
    source = root / "agent-templates" / "builder.md"
    source.write_text(source.read_text(encoding="utf-8").replace("不加特判", marker), encoding="utf-8")
    return root


def test_templates_come_from_the_wheels_own_assets(project: Path, tmp_path: Path, monkeypatch) -> None:
    """Design §10.4 A: a wheel carries the template sources in aiteam/_shipped/; a plugin root in the
    environment or a plugin recorded in the config folder is not read."""
    from aiteam.services import agent_template_registry as registry

    wheel = tmp_path / "site-packages" / "aiteam" / "_shipped"
    shutil.copytree(_plugin_copy(tmp_path, "包内的模板"), wheel)
    monkeypatch.setattr(registry, "WHEEL_ASSETS", wheel)
    monkeypatch.setattr(registry, "PLUGIN_AGENTS_DIR", tmp_path / "site-packages" / "plugin" / "agents")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(_plugin_copy(tmp_path / "elsewhere", "插件目录里的模板")))
    _fill(project, "builder", "## commit\n- x\n")
    result = runner.invoke(app, ["agents", "compose", "--project", str(project)])
    assert result.exit_code == 0, result.output
    composed = (project / ".claude" / "agents" / "builder.md").read_text(encoding="utf-8")
    assert "包内的模板" in composed and "插件目录里的模板" not in composed


def test_no_template_source_anywhere_is_an_error(project: Path, tmp_path: Path, monkeypatch) -> None:
    from aiteam.services import agent_template_registry as registry

    monkeypatch.setattr(registry, "WHEEL_ASSETS", tmp_path / "site-packages" / "aiteam" / "_shipped")
    monkeypatch.setattr(registry, "PLUGIN_AGENTS_DIR", tmp_path / "site-packages" / "plugin" / "agents")
    _fill(project, "builder", "## commit\n- x\n")
    result = runner.invoke(app, ["agents", "compose", "--project", str(project)])
    assert result.exit_code == 1 and "找不到模板源" in result.output, result.output


# ---------------------------------------------------------------------------
# The project's Codex role files (.codex/agents, §7.7), through the CLI
# ---------------------------------------------------------------------------

def _codex_role(project: Path, name: str) -> Path:
    return project / ".codex" / "agents" / f"{name}.toml"


def test_a_project_with_codex_gets_role_files_from_the_same_fill(project: Path, templates: Path) -> None:
    import tomllib

    (project / ".codex").mkdir()
    _fill(project, "builder", "## commit\n- 不提交，改动留在工作树里。\n")
    result = _compose(project, templates)
    assert result.exit_code == 0, result.output
    role = _codex_role(project, "builder")
    text = role.read_text(encoding="utf-8")
    assert ac.is_generated(text)
    assert ac.composed_from(text) == _source(templates, "builder").sha256
    parsed = tomllib.loads(text)
    assert parsed["name"] == "builder" and set(parsed) == {"name", "description", "developer_instructions"}
    claude_version = (project / ".claude" / "agents" / "builder.md").read_text(encoding="utf-8")
    _meta, body = ac.agent_frontmatter.split(claude_version)
    assert parsed["developer_instructions"] == "\n".join(body).strip("\n") + "\n"
    assert "不提交，改动留在工作树里" in parsed["developer_instructions"]
    assert _compose(project, templates, "--check").exit_code == 0

    role.write_text(text.replace("不提交，改动留在工作树里", "直接推送"), encoding="utf-8")
    check = _compose(project, templates, "--check")
    assert check.exit_code == 1 and ".codex/agents/builder.toml" in check.output
    assert _compose(project, templates).exit_code == 0
    assert role.read_text(encoding="utf-8") == text


def test_codex_role_files_only_where_the_project_has_codex_or_asks(project: Path, templates: Path) -> None:
    _fill(project, "reviewer", "## checks\n- 必查一。\n")
    assert _compose(project, templates).exit_code == 0
    assert not (project / ".codex").exists()
    assert _compose(project, templates, "--codex").exit_code == 0
    assert ac.is_generated(_codex_role(project, "reviewer").read_text(encoding="utf-8"))


def test_a_handwritten_codex_role_is_never_overwritten(project: Path, templates: Path) -> None:
    (project / ".codex" / "agents").mkdir(parents=True)
    mine = _codex_role(project, "builder")
    mine.write_text('name = "builder"\ndescription = "mine"\ndeveloper_instructions = "mine"\n', encoding="utf-8")
    _fill(project, "builder", "## commit\n- 不提交。\n")
    result = _compose(project, templates)
    assert result.exit_code == 1 and "手写文件" in result.output
    assert mine.read_text(encoding="utf-8").startswith('name = "builder"\ndescription = "mine"')
    assert not (project / ".claude" / "agents" / "builder.md").exists(), "refused as a whole"


def test_a_removed_fill_takes_its_codex_role_with_it(project: Path, templates: Path) -> None:
    (project / ".codex").mkdir()
    fill = _fill(project, "builder", "## commit\n- 不提交。\n")
    _fill(project, "reviewer", "## checks\n- 必查一。\n")
    assert _compose(project, templates).exit_code == 0
    (project / ".codex" / "agents" / "personal.toml").write_text('name = "personal"\n', encoding="utf-8")
    fill.unlink()
    assert _compose(project, templates).exit_code == 0
    assert sorted(p.name for p in (project / ".codex" / "agents").glob("*.toml")) == ["personal.toml", "reviewer.toml"]


# ---------------------------------------------------------------------------
# Links: a project file or folder that is a link is the user's (services.managed_paths)
# ---------------------------------------------------------------------------

def _elsewhere_project(tmp_path: Path, templates: Path) -> Path:
    """Another project's composed files: generated bytes that live outside this project."""
    other = tmp_path / "other-project"
    (other / ".claude" / "agent-slots").mkdir(parents=True)
    (other / ".codex").mkdir()
    _fill(other, "builder", "## commit\n- 别的项目的规则。\n")
    _fill(other, "reviewer", "## checks\n- 别的项目的必查项。\n")
    assert _compose(other, templates).exit_code == 0
    return other


def _snapshot(folder: Path) -> dict[str, bytes]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def test_a_linked_role_file_is_never_written_through(project: Path, templates: Path, tmp_path: Path) -> None:
    other = _elsewhere_project(tmp_path, templates)
    before = _snapshot(other)
    (project / ".codex" / "agents").mkdir(parents=True)
    _codex_role(project, "builder").symlink_to(_codex_role(other, "builder"))
    _fill(project, "builder", "## commit\n- 本项目不提交。\n")
    result = _compose(project, templates)
    assert result.exit_code == 1 and "链接" in result.output and ".codex/agents/builder.toml" in result.output
    assert _snapshot(other) == before
    assert not (project / ".claude" / "agents" / "builder.md").exists(), "refused as a whole"


@pytest.mark.parametrize("folder", [".codex/agents", ".claude/agents"])
def test_a_linked_agents_folder_is_neither_written_nor_cleaned(project: Path, templates: Path, tmp_path: Path,
                                                               folder: str) -> None:
    other = _elsewhere_project(tmp_path, templates)
    before = _snapshot(other)
    (project / ".codex").mkdir()
    (project / folder).symlink_to(other / folder, target_is_directory=True)
    _fill(project, "builder", "## commit\n- 本项目不提交。\n")  # reviewer there looks like an orphan of ours
    result = _compose(project, templates)
    assert result.exit_code == 1 and "链接" in result.output and folder in result.output
    assert _snapshot(other) == before, "nothing written into or deleted from the other project"
    assert _compose(project, templates, "--check").exit_code == 1
    assert _snapshot(other) == before


def test_a_project_folder_that_is_a_link_composes_normally(project: Path, templates: Path, tmp_path: Path) -> None:
    """Maintainer ruling 2026-11-29: the project root may be a link (CLI and library alike)."""
    linked = tmp_path / "linked-project"
    linked.symlink_to(project, target_is_directory=True)
    (project / ".codex").mkdir()
    _fill(project, "builder", "## commit\n- 不提交。\n")
    plan = ac.plan_project(linked, templates)
    assert ac.write_project_plan(plan)
    assert ac.is_generated((project / ".claude" / "agents" / "builder.md").read_text(encoding="utf-8"))
    assert ac.is_generated(_codex_role(project, "builder").read_text(encoding="utf-8"))
    assert _compose(linked, templates, "--check").exit_code == 0

#!/usr/bin/env python3
"""The upgrade facts of a release: what changes for a user between two commits.

    python3 scripts/release_facts.py <previous release> <candidate> [--repo DIR] [--json OUT]

Read from Git alone (``git show`` of both commits), so it runs on any pair, also on a
throwaway clone. Each fact is something the upgrade notes must answer for (restart,
trust the hooks again, enable by hand, nothing), and the facts decide which conditional
modules of the release checklist apply:

  * interface generation (scripts/api_contract.json) and schema generation
    (scripts/schema_generation.json) before and after;
  * REST routes removed or added (declared in src/aiteam/api/routes, read statically),
    and, when both commits record the interface shape, every breaking change of it;
  * MCP tools and command-line commands removed or added;
  * Claude Code hook registration (events, scripts) and the Codex hook registration and
    trust lock;
  * dependency specifications added, removed or changed (Python and the Dashboard);
  * paths that by default count as a change that cannot be undone
    (docs/finding-triage-standard.md, section on irreversible changes);
  * whether the Codex surface changed, and whether its registration and its scripts
    changed in the same release (they should not);
  * whether the database shape or its migrations changed (the upgrade drill applies).

Facts are stated, not judged; the rehearsal judges whether the notes cover them.
Exit: 0 facts listed, 2 a commit could not be read.
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import importlib.util
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ROUTES = "src/aiteam/api/routes"
TOOLS = "src/aiteam/mcp/tools"
CLI = "src/aiteam/cli"
CC_HOOKS = "plugin/hooks/hooks.json"
CODEX = "plugin/harness/codex/"
CODEX_REGISTRATION = ("plugin/harness/codex/hooks.json", "plugin/harness/codex/hook-trust.lock",
                      "plugin/harness/codex/surface.py")
# Changing these counts as irreversible unless a reviewer accepts written reasons
# (docs/finding-triage-standard.md lists them; tests/unit/scripts/test_release_facts.py
# reads that list and keeps this one the same).
IRREVERSIBLE = ("migrations/*", "scripts/migrate_*.py", "install.py", "scripts/uninstall.py",
                "scripts/codex_adapter.py", "*hook_versions.py", "src/aiteam/data_dir_migration.py")
COLUMNS_FILE, COLUMNS_NAME = "src/aiteam/storage/connection.py", "COLUMNS_TO_ENSURE"
SCHEMA_FILES = ("src/aiteam/storage/models.py", COLUMNS_FILE, "scripts/schema_generation.json", "migrations/*")
_METHODS = {"get", "post", "put", "delete", "patch"}


def _load(name: str, path: Path):
    """A script loaded from its file (scripts/ is not a package)."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


triage = _load("_facts_dependency_triage", Path(__file__).with_name("dependency_triage.py"))


class Repo:
    def __init__(self, path: Path) -> None:
        self.path = path

    def git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(self.path), *args], capture_output=True,
                              check=False, text=True, encoding="utf-8", errors="replace")

    def show(self, rev: str, path: str) -> str | None:
        result = self.git("show", f"{rev}:{path}")
        return result.stdout if result.returncode == 0 else None

    def files(self, rev: str, folder: str) -> list[str]:
        return self.git("ls-tree", "-r", "--name-only", rev, folder).stdout.splitlines()


# ---------------------------------------------------------------- what each commit declares


def generations(repo: Repo, rev: str) -> dict:
    contract = repo.show(rev, "scripts/api_contract.json")
    schema = repo.show(rev, "scripts/schema_generation.json")
    schema_data = json.loads(schema) if schema else {}
    return {"api_contract": json.loads(contract)["contract"].get("current") if contract else None,
            "schema_generation": schema_data.get("generation"), "schema_digest": schema_data.get("migration_digest")}


def _string(node: ast.AST | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def routes(repo: Repo, rev: str) -> set[str]:
    """``METHOD /path`` of every route declared with ``@router.<method>("...")``."""
    found = set()
    for path in (p for p in repo.files(rev, ROUTES) if p.endswith(".py")):
        tree = ast.parse(repo.show(rev, path) or "")
        prefixes = {target.id: _string(next((k.value for k in node.value.keywords if k.arg == "prefix"), None)) or ""
                    for node in ast.walk(tree) if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                    and getattr(node.value.func, "id", None) == "APIRouter"
                    for target in node.targets if isinstance(target, ast.Name)}
        for node in ast.walk(tree):
            for deco in getattr(node, "decorator_list", []):
                func = deco.func if isinstance(deco, ast.Call) else None
                if isinstance(func, ast.Attribute) and func.attr in _METHODS and isinstance(func.value, ast.Name) \
                        and func.value.id in prefixes and deco.args and _string(deco.args[0]) is not None:
                    found.add(f"{func.attr.upper()} {prefixes[func.value.id]}{_string(deco.args[0])}")
    return found


def _decorated(tree: ast.AST, attr: str) -> list[tuple[str, ast.FunctionDef, ast.Call]]:
    """``(owner, function, decorator)`` for every ``@owner.<attr>(...)``."""
    triples = []
    for node in ast.walk(tree):
        for deco in getattr(node, "decorator_list", []):
            if isinstance(deco, ast.Call) and isinstance(deco.func, ast.Attribute) and deco.func.attr == attr \
                    and isinstance(deco.func.value, ast.Name):
                triples.append((deco.func.value.id, node, deco))
    return triples


def mcp_tools(repo: Repo, rev: str) -> set[str]:
    found = set()
    for path in (p for p in repo.files(rev, TOOLS) if p.endswith(".py")):
        for owner, node, deco in _decorated(ast.parse(repo.show(rev, path) or ""), "tool"):
            if owner == "mcp":
                found.add(next((_string(k.value) for k in deco.keywords if k.arg == "name"), None) or node.name)
    return found


def _commands(tree: ast.AST, owner: str) -> set[str]:
    """The commands of the Typer app named ``owner``, declared either way: ``@owner.command("x")`` on a function,
    or ``owner.command("x")(f)``."""
    declared = {(_string(deco.args[0]) if deco.args else None) or node.name.replace("_", "-")
                for app, node, deco in _decorated(tree, "command") if app == owner}
    for node in ast.walk(tree):
        call = node.func if isinstance(node, ast.Call) else None
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "command" \
                and isinstance(call.func.value, ast.Name) and call.func.value.id == owner and node.args:
            named = _string(call.args[0]) if call.args else None
            target = node.args[0]
            declared.add(named or getattr(target, "attr", getattr(target, "id", "")).replace("_", "-"))
    return declared


def _groups(tree: ast.AST, owner: str) -> list[tuple[str, ast.expr]]:
    """``(name, app)`` of every ``owner.add_typer(app, name="name")``."""
    return [(group, node.args[0]) for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "add_typer"
            and isinstance(node.func.value, ast.Name) and node.func.value.id == owner and node.args
            and (group := next((_string(k.value) for k in node.keywords if k.arg == "name"), None))]


def cli_commands(repo: Repo, rev: str) -> set[str]:
    """Every ``aiteam ...`` command as the Typer apps declare them, groups within groups included: a group is
    another module's ``app`` (``module.app``) or an app of the same module (a name). A group with no command
    of its own (a callback only) is listed itself."""
    def walk(tree: ast.AST, owner: str, prefix: str) -> set[str]:
        found = {f"{prefix} {name}" for name in _commands(tree, owner)}
        for group, target in _groups(tree, owner):
            if isinstance(target, ast.Name):
                found |= walk(tree, target.id, f"{prefix} {group}") or {f"{prefix} {group}"}
            elif isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
                source = repo.show(rev, f"{CLI}/commands/{target.value.id}.py")
                found |= (walk(ast.parse(source), target.attr, f"{prefix} {group}") if source is not None
                          else set()) or {f"{prefix} {group}"}
        return found

    return walk(ast.parse(repo.show(rev, f"{CLI}/app.py") or ""), "app", "aiteam")


def cc_hooks(repo: Repo, rev: str) -> set[str]:
    data = json.loads(repo.show(rev, CC_HOOKS) or "{}").get("hooks", {})
    return {f"{event} {script}" for event, groups in data.items() for group in groups for hook in group["hooks"]
            for script in re.findall(r"/hooks/([\w.-]+\.py)", hook.get("command", ""))}


def codex_hooks(repo: Repo, rev: str) -> set[str]:
    """Every registration: the script a command starts, or the server and tool Codex calls itself."""
    data = json.loads(repo.show(rev, CODEX_REGISTRATION[0]) or "{}").get("hooks", {})
    return {f"{event} {what}" for event, groups in data.items() for group in groups for hook in group["hooks"]
            for what in ([f"{hook['server']}/{hook['tool']}"] if hook.get("type") == "mcp_tool"
                         else re.findall(r"/([\w.-]+\.py)", hook.get("command", "")))}


def trust_lock(repo: Repo, rev: str) -> dict[str, str]:
    data = json.loads(repo.show(rev, CODEX_REGISTRATION[1]) or "{}")
    return {entry["key"]: entry.get("handler_sha256") or entry.get("command_sha256", "")
            for entry in data.get("entries", [])}


def dependencies(repo: Repo, rev: str) -> dict[str, str]:
    """The runtime dependencies: Python's as the dependency triage counts them (optional extras but dev
    included), the dashboard's ``dependencies``."""
    found = {}
    for spec in triage.runtime_requirements(tomllib.loads(repo.show(rev, "pyproject.toml") or "")):
        name = re.match(r"[A-Za-z0-9_.\-\[\]]+", spec).group(0).lower()
        found[f"python {name}"] = spec
    for name, spec in json.loads(repo.show(rev, "dashboard/package.json") or "{}").get("dependencies", {}).items():
        found[f"dashboard {name}"] = spec
    return found


def columns_to_ensure(repo: Repo, rev: str) -> str | None:
    """The column backfill list at ``rev``, as a comparable dump (None when absent)."""
    tree = ast.parse(repo.show(rev, COLUMNS_FILE) or "")
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign | ast.AnnAssign) or node.value is None:
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if any(isinstance(t, ast.Name) and t.id == COLUMNS_NAME for t in targets):
            return ast.dump(node.value)
    return None


# ---------------------------------------------------------------- the facts


def _diff(before: set[str], after: set[str]) -> dict[str, list[str]]:
    return {"removed": sorted(before - after), "added": sorted(after - before)}


def _changes(before: dict[str, str], after: dict[str, str]) -> dict[str, list[str]]:
    both = set(before) & set(after)
    return {"removed": sorted(f"{k}: {before[k]}" for k in set(before) - set(after)),
            "added": sorted(f"{k}: {after[k]}" for k in set(after) - set(before)),
            "changed": sorted(f"{k}: {before[k]} -> {after[k]}" for k in both if before[k] != after[k])}


def plugin_entries(repo: Repo, rev: str) -> set[str]:
    """Slash commands and skills the plugin ships."""
    return {f"command {Path(p).stem}" for p in repo.files(rev, "plugin/commands") if p.endswith(".md")} | {
        f"skill {Path(p).parent.name}" for p in repo.files(rev, "plugin/skills") if p.endswith("/SKILL.md")}


def _matches(path: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatch(path, pattern) for pattern in patterns)


def contract_breaks(repo: Repo, previous: str, candidate: str) -> list[str] | None:
    """Breaking changes between the two recorded interface shapes; None when either has none."""
    before, after = (repo.show(rev, "scripts/api_contract.json") for rev in (previous, candidate))
    script = repo.path / "scripts" / "check_api_contract.py"
    if before is None or after is None or not script.is_file():
        return None
    changes = _load("_contract_for_facts", script).compare(json.loads(before)["routes"], json.loads(after)["routes"])
    return [change.line() for change in changes if change.breaking]


def facts(repo: Repo, previous: str, candidate: str) -> dict:
    for rev in (previous, candidate):
        if repo.git("rev-parse", "--verify", f"{rev}^{{commit}}").returncode != 0:
            raise ValueError(f"读不到提交 {rev}")
    paths = repo.git("diff", "--name-only", previous, candidate).stdout.splitlines()
    pairs = {name: (read(repo, previous), read(repo, candidate)) for name, read in (
        ("routes", routes), ("mcp_tools", mcp_tools), ("cli_commands", cli_commands), ("cc_hooks", cc_hooks),
        ("codex_hooks", codex_hooks), ("plugin_entries", plugin_entries))}
    gens = {"previous": generations(repo, previous), "candidate": generations(repo, candidate)}
    irreversible = [p for p in paths if _matches(p, IRREVERSIBLE)]
    if columns_to_ensure(repo, previous) != columns_to_ensure(repo, candidate):
        irreversible.insert(0, f"{COLUMNS_FILE} ({COLUMNS_NAME})")
    codex_paths = [p for p in paths if p.startswith(CODEX)]
    codex_registration = [p for p in codex_paths if p in CODEX_REGISTRATION]
    codex_scripts = [p for p in codex_paths if p.startswith(f"{CODEX}hooks/") and p.endswith(".py")]
    schema = [p for p in paths if _matches(p, SCHEMA_FILES)]
    result = {
        "previous": previous, "candidate": candidate, "changed_files": len(paths),
        "generations": gens,
        **{name: _diff(*pair) for name, pair in pairs.items()},
        "interface_breaking": contract_breaks(repo, previous, candidate),
        "trust_lock": _changes(trust_lock(repo, previous), trust_lock(repo, candidate)),
        "dependencies": _changes(dependencies(repo, previous), dependencies(repo, candidate)),
        "irreversible_paths": irreversible,
        "codex": {"changed": codex_paths, "registration": codex_registration, "scripts": codex_scripts},
        "schema_paths": schema,
    }
    schema_generation = gens["candidate"]["schema_generation"]
    hook_events = {item.split()[0] for item in result["cc_hooks"]["added"]} - {
        item.split()[0] for item in pairs["cc_hooks"][0]}
    result["modules"] = {
        "codex_surface": bool(codex_paths),
        "irreversible": bool(irreversible),
        "upgrade_drill": bool(schema) or gens["previous"]["schema_generation"] != schema_generation,
        "new_hook_event": sorted(hook_events),
        "codex_registration_and_scripts_together": bool(codex_registration and codex_scripts),
    }
    return result


def render(found: dict) -> str:
    gens = found["generations"]
    lines = [f"升级事实表 {found['previous']} -> {found['candidate']}（{found['changed_files']} 个文件有改动）", ""]
    lines.append(f"接口代号 {gens['previous']['api_contract']} -> {gens['candidate']['api_contract']}；"
                 f"结构代号 {gens['previous']['schema_generation']} -> {gens['candidate']['schema_generation']}")
    for key, title in (("routes", "REST 路由"), ("mcp_tools", "MCP 工具"), ("cli_commands", "命令行命令"),
                       ("cc_hooks", "Claude Code hook 注册"), ("codex_hooks", "Codex hook 注册"),
                       ("plugin_entries", "插件命令与技能"),
                       ("trust_lock", "Codex 授信锁"), ("dependencies", "依赖")):
        for change, items in found[key].items():
            if items:
                lines.append(f"{title} {change} {len(items)}：" + "；".join(items[:40])
                             + (f"；…另 {len(items) - 40} 项" if len(items) > 40 else ""))
    breaking = found["interface_breaking"]
    lines.append("接口不兼容改动：" + ("两边没有都记录接口形状，未比" if breaking is None
                                    else f"{len(breaking)} 处" + "".join(f"\n  {b}" for b in breaking[:40])))
    lines.append("默认判含无法撤销的改动：" + ("；".join(found["irreversible_paths"]) or "无"))
    lines.append("迁移或表结构相关：" + ("；".join(found["schema_paths"]) or "无"))
    lines.append("Codex 面改动：" + (f"{len(found['codex']['changed'])} 个文件" if found["codex"]["changed"] else "无"))
    lines.append("生效的条件模块：" + json.dumps(found["modules"], ensure_ascii=False))
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("previous", help="previous release (tag or commit)")
    parser.add_argument("candidate", help="release candidate (commit)")
    parser.add_argument("--repo", type=Path, default=ROOT, help="repository (default: this one)")
    parser.add_argument("--json", type=Path, help="write the facts as JSON")
    args = parser.parse_args()
    try:
        found = facts(Repo(args.repo), args.previous, args.candidate)
    except ValueError as exc:
        print(f"✗ {exc}")
        return 2
    if args.json:
        args.json.write_text(json.dumps(found, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(render(found))
    return 0


if __name__ == "__main__":
    sys.exit(main())

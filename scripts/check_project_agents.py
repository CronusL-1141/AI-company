#!/usr/bin/env python3
"""I23 - this repo's project-level agents are exactly the composition of its slot fills.

CC resolves an agent by its frontmatter name, project level first: a file in
``.claude/agents`` replaces the shipped template of the same name for every
dispatch made in this repo. Those files are generated: ``.claude/agent-slots/<name>.md``
fills the slots of ``plugin/agent-templates/<name>.md`` and ``aiteam agents compose``
writes ``.claude/agents/<name>.md`` (aiteam.services.agent_compose). The danger
they guard against is the old one: the shipped template changes and the project copy
does not, so this repo keeps dispatching a stale template while every other user
gets the new one. (The directory was once deleted outright over 22 stale copies.)

Assertions:
1. ``.claude/agent-slots/`` exists with at least one fill (an emptied directory
   must not pass silently and take the check offline).
2. Every fill names an existing template, fills only slots it has, leaves none
   empty, and uses no forbidden heading (the compose rules).
3. ``.claude/agents/`` (recursive, as CC scans it) holds exactly the composed
   files, byte-equal to a fresh composition against this repo's own template
   sources. No hand-written project agent: the fixed text of every template
   reaches this repo word for word, and only slot contents differ. When the repo
   has a ``.codex/`` folder, ``.codex/agents/*.toml`` is held to the same rule
   (compose writes the Codex role files there from the same fills).
4. Declared names are unique within each folder (the host would keep only one of two).

Fix: edit the fill, then ``PYTHONPATH=src python3 -m aiteam agents compose`` from the
root of the tree being checked (the installed ``aiteam`` runs the main checkout's code).
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from aiteam.services.agent_compose import (  # noqa: E402
    AGENTS_DIR,
    CODEX_AGENTS_DIR,
    FILL_DIR,
    ComposeError,
    ProjectPlan,
    declared_name,
    drift,
    plan_project,
)

TEMPLATES = ROOT / "plugin" / "agent-templates"
# (folder, files the host reads there): Claude Code's project agents, Codex's project roles.
PROJECT_FOLDERS = ((AGENTS_DIR, "*.md"), (CODEX_AGENTS_DIR, "*.toml"))


def folder_problems(plan: ProjectPlan, folder: Path, pattern: str) -> list[str]:
    """Hand-written files and duplicate names in one project agents folder (recursive, as the hosts scan it)."""
    base = ROOT / folder
    files = sorted(base.rglob(pattern)) if base.is_dir() else []
    problems = [f"{p.relative_to(ROOT).as_posix()}: 手写的项目级 agent（本仓库只允许合成版）"
                for p in files if p not in plan.outputs and p not in plan.orphans]
    seen: dict[str, Path] = {}
    for path in files:
        name = declared_name(path) or path.stem
        if name in seen:
            problems.append(f"{path.relative_to(ROOT).as_posix()}: name `{name}` 与 "
                            f"{seen[name].relative_to(ROOT).as_posix()} 重复")
        seen.setdefault(name, path)
    return problems


def main() -> int:
    fills = sorted((ROOT / FILL_DIR).glob("*.md"))
    if not fills:
        print(f"[FAIL] I23: {FILL_DIR.as_posix()} 不存在或没有填充文件 —— 项目扩展整体丢失")
        return 1
    try:
        plan = plan_project(ROOT, TEMPLATES)
    except ComposeError as exc:
        print("[FAIL] I23:\n" + "\n".join(f"  - {p}" for p in exc.problems))
        return 1
    problems = drift(plan)
    for folder, pattern in PROJECT_FOLDERS:
        problems += folder_problems(plan, folder, pattern)
    if problems:
        print("[FAIL] I23:\n" + "\n".join(f"  - {p}" for p in problems)
              + "\n  修法：改 .claude/agent-slots 后在本树根运行 PYTHONPATH=src python3 -m aiteam agents compose")
        return 1
    folders = " 与 ".join(f.as_posix() for f in (AGENTS_DIR, *([CODEX_AGENTS_DIR] if plan.codex else [])))
    print(f"[OK] I23: {len(fills)} 份填充文件，{folders} 恰为其合成结果")
    return 0


if __name__ == "__main__":
    sys.exit(main())

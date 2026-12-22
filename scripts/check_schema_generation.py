#!/usr/bin/env python3
"""I42: the migration code and the schema generation move together.

A database records the highest schema generation that opened it, and code that does not
read that generation refuses to start on it (aiteam.storage.schema_generation; design
docs/shared-local-service-design.md 4.7). That only protects anyone if the generation
goes up when the code that shapes a database changes in a way older code cannot
handle. This check keeps a digest of that code in scripts/schema_generation.json
beside the generation it was recorded at, and fails when either moved alone:

  * the digest changed, the generation did not: decide. Older code cannot handle the
    change (a dropped table, column or index; a changed set of captured tables or
    trigger; a startup rewrite by new rules) -> raise SCHEMA_GENERATION. It can (a
    new table, a nullable column, an index older code does not mind) -> keep it.
    Either way, record the digest with the reason.
  * the generation changed, the record did not: record it.

It also holds READABLE_GENERATION, the highest generation the code opens, to
SCHEMA_GENERATION or one more: a release may read what the next one starts to write, and
no generation beyond that is defined yet.

The digest leaves comments, docstrings and spacing out, so it moves with code only:

  * models.py and the sync table sets and triggers, whole;
  * connection.py but for its engine and session plumbing;
  * the startup steps of api/deps.py that rewrite rows once the schema is current
    (_STARTUP_STEPS) and every definition of deps.py they reach;
  * the repository methods those steps call to rewrite rows (named backfill_*), and
    the private methods and module definitions of repository.py they reach.

Not covered: what the startup code calls in the repository to read rows or to write
a row it picked itself (list_*, get_*, update_team, upsert_tag ...), as the covered
startup code chooses the rows; and names imported from other modules (the stage
mapping types.STAGE_TO_STATUS feeds the dual-axis backfill). A repository method
written for a startup rewrite is named backfill_* so this check follows it.

Usage: python3 scripts/check_schema_generation.py [--record REASON]
Exit: 0 = in step (or recorded), 1 = out of step.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import io
import json
import re
import sys
import tokenize
from collections.abc import Callable, Iterable
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RECORD = ROOT / "scripts" / "schema_generation.json"
GENERATION_SOURCE = ROOT / "src" / "aiteam" / "storage" / "schema_generation.py"

MODELS = "src/aiteam/storage/models.py"
CONNECTION = "src/aiteam/storage/connection.py"
SYNC_TABLES = "src/aiteam/sync/tables.py"
SYNC_CHANGELOG = "src/aiteam/sync/changelog.py"
DEPS = "src/aiteam/api/deps.py"
REPOSITORY = "src/aiteam/storage/repository.py"
# The files the digest covers, in the order it reads them.
COVERED = (MODELS, CONNECTION, SYNC_TABLES, SYNC_CHANGELOG, DEPS, REPOSITORY)

# Engine and session plumbing of connection.py: everything else there shapes databases.
_CONNECTION_PLUMBING = frozenset({
    "logger", "default_db_path", "_default_db_url", "_default_url", "default_db_url", "sqlite_file",
    "__getattr__", "get_engine", "get_session", "_commit", "savepoint", "_unit_of_work", "unit_of_work",
    "begin_write", "close_db",
})
# What init_dependencies runs that rewrites rows once the schema is current.
_STARTUP_STEPS = ("_run_migrations", "_run_startup_backfills", "_auto_create_projects")
_REPOSITORY_CLASS = "StorageRepository"
_BACKFILL_PREFIX = "backfill_"


def _names(node: ast.stmt) -> list[str]:
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return [node.name]
    if isinstance(node, ast.Assign):
        return [target.id for target in node.targets if isinstance(target, ast.Name)]
    if isinstance(node, ast.AnnAssign | ast.AugAssign) and isinstance(node.target, ast.Name):
        return [node.target.id]
    return []


def _is_docstring(node: ast.stmt) -> bool:
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)


def _definitions(tree: ast.Module) -> list[ast.stmt]:
    """The module's top-level statements but its docstring and imports."""
    return [node for node in tree.body if not isinstance(node, ast.Import | ast.ImportFrom) and not _is_docstring(node)]


def _by_name(nodes: Iterable[ast.stmt]) -> dict[str, ast.stmt]:
    return {name: node for node in nodes for name in _names(node)}


def _named_in(node: ast.AST, definitions: dict[str, ast.stmt]) -> list[ast.stmt]:
    """The *definitions* that *node* refers to by name."""
    return [definitions[name.id] for name in ast.walk(node) if isinstance(name, ast.Name) and name.id in definitions]


def _reach(roots: Iterable[ast.AST], follow: Callable[[ast.AST], list[ast.stmt]]) -> list[ast.AST]:
    """*roots* and every node *follow* leads to from them, transitively."""
    reached: dict[int, ast.AST] = {}
    pending = list(roots)
    while pending:
        node = pending.pop()
        if id(node) not in reached:
            reached[id(node)] = node
            pending.extend(follow(node))
    return list(reached.values())


def _shapes_databases(node: ast.stmt) -> bool:
    names = _names(node)
    return not names or not set(names) <= _CONNECTION_PLUMBING


def _startup_code(tree: ast.Module) -> list[ast.AST]:
    """The startup steps of deps.py and every deps.py definition they reach."""
    definitions = _by_name(_definitions(tree))
    missing = [step for step in _STARTUP_STEPS if step not in definitions]
    if missing:
        raise SystemExit(f"❌ {DEPS} 里找不到启动步骤 {', '.join(missing)}：改了名就同步本检查的 _STARTUP_STEPS")
    return _reach([definitions[step] for step in _STARTUP_STEPS], lambda node: _named_in(node, definitions))


def _backfill_code(tree: ast.Module, startup: list[ast.AST]) -> list[ast.AST]:
    """The repository's backfill_* methods the startup code calls, and the private
    methods and module definitions of repository.py they reach."""
    definitions = _by_name(_definitions(tree))
    repository = definitions.pop(_REPOSITORY_CLASS, None)
    if not isinstance(repository, ast.ClassDef):
        raise SystemExit(f"❌ {REPOSITORY} 里找不到 class {_REPOSITORY_CLASS}")
    methods = {node.name: node for node in repository.body if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)}
    called = {node.attr for code in startup for node in ast.walk(code) if isinstance(node, ast.Attribute)}

    def follow(node: ast.AST) -> list[ast.stmt]:
        private = {attribute.attr for attribute in ast.walk(node)
                   if isinstance(attribute, ast.Attribute) and attribute.attr.startswith("_")}
        return [methods[name] for name in sorted(private & methods.keys())] + _named_in(node, definitions)

    return _reach([methods[name] for name in sorted(called & methods.keys()) if name.startswith(_BACKFILL_PREFIX)],
                  follow)


def _first_line(node: ast.AST) -> int:
    """Where *node* starts, its decorators included."""
    return min([node.lineno, *(decorator.lineno for decorator in getattr(node, "decorator_list", []))])


def _docstring_lines(node: ast.AST) -> set[int]:
    lines: set[int] = set()
    for inner in ast.walk(node):
        if isinstance(inner, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) and inner.body:
            first = inner.body[0]
            if _is_docstring(first) and first.lineno > inner.lineno:
                lines.update(range(first.lineno, first.end_lineno + 1))
    return lines


def code_text(source: str, nodes: Iterable[ast.AST]) -> str:
    """The lines of *nodes* in *source*, in source order, without comments and
    docstrings, each with its whitespace collapsed (the same on every Python)."""
    lines = source.splitlines()
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.COMMENT:
            row, column = token.start
            lines[row - 1] = lines[row - 1][:column]
    kept = []
    for node in sorted(nodes, key=_first_line):
        skipped = _docstring_lines(node)
        for number in range(_first_line(node), node.end_lineno + 1):
            text = " ".join(lines[number - 1].split())
            if text and number not in skipped:
                kept.append(text)
    return "\n".join(kept)


def covered_code(root: Path = ROOT) -> dict[str, str]:
    """The code the digest covers, file by file."""
    sources = {relative: (root / relative).read_text(encoding="utf-8") for relative in COVERED}
    trees = {relative: ast.parse(source) for relative, source in sources.items()}
    startup = _startup_code(trees[DEPS])
    chosen = {
        MODELS: _definitions(trees[MODELS]),
        CONNECTION: [node for node in _definitions(trees[CONNECTION]) if _shapes_databases(node)],
        SYNC_TABLES: _definitions(trees[SYNC_TABLES]),
        SYNC_CHANGELOG: _definitions(trees[SYNC_CHANGELOG]),
        DEPS: startup,
        REPOSITORY: _backfill_code(trees[REPOSITORY], startup),
    }
    return {relative: code_text(sources[relative], chosen[relative]) for relative in COVERED}


def migration_digest(root: Path = ROOT) -> str:
    digest = hashlib.sha256()
    for relative, text in covered_code(root).items():
        digest.update(f"--- {relative}\n".encode())
        digest.update(text.encode())
    return digest.hexdigest()


def _generation(symbol: str, source: Path) -> int:
    found = re.search(rf"^{symbol} = (\d+)$", source.read_text(encoding="utf-8"), re.MULTILINE)
    if not found:
        raise SystemExit(f"❌ {source.name} 里找不到 {symbol} = <整数>")
    return int(found.group(1))


def code_generation(source: Path = GENERATION_SOURCE) -> int:
    return _generation("SCHEMA_GENERATION", source)


def readable_generation(source: Path = GENERATION_SOURCE) -> int:
    return _generation("READABLE_GENERATION", source)


def readable_problems(generation: int, readable: int) -> list[str]:
    """What is wrong with the highest generation the code opens; empty when nothing is."""
    if readable in (generation, generation + 1):
        return []
    return [f"READABLE_GENERATION 是 {readable}，只能等于 SCHEMA_GENERATION（{generation}）或比它大 1："
            "更低就打不开自己写的库，更高的那一代还没有定义"]


def verdict(record: dict, digest: str, generation: int) -> list[str]:
    """What is out of step between the record and the code; empty when nothing is."""
    if record.get("generation") == generation and record.get("migration_digest") == digest:
        return []
    if record.get("generation") != generation:
        return [f"SCHEMA_GENERATION 是 {generation}，记录里是 {record.get('generation')}：抬了代号就把摘要一起记下"]
    return [f"迁移相关代码变了（摘要 {str(record.get('migration_digest'))[:12]} → {digest[:12]}），结构代号仍是 "
            f"{generation}。旧代码处理不了这次改动（删表、删列、删索引，改了记变更的表或触发器，按新规则改写已有行）"
            "就把 SCHEMA_GENERATION 加一；处理得了（新表、可空列、旧代码不在意的索引）就不动代号。"
            "两种都要记下摘要与理由"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--record", metavar="REASON", help="record the current digest and generation, with why")
    args = parser.parse_args()
    digest, generation = migration_digest(), code_generation()
    if args.record:
        RECORD.write_text(json.dumps({"generation": generation, "migration_digest": digest,
                                      "reason": args.record}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"已记录：结构第 {generation} 代，摘要 {digest[:12]}")
        return 0
    try:
        record = json.loads(RECORD.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"❌ 读不了 {RECORD.relative_to(ROOT)}：{exc}")
        return 1
    readable = readable_generation()
    out_of_step = verdict(record, digest, generation)
    problems = out_of_step + readable_problems(generation, readable)
    if problems:
        print("\n".join(f"❌ {problem}" for problem in problems))
        if out_of_step:
            print('   记录：python3 scripts/check_schema_generation.py --record "<理由>"')
        return 1
    print(f"结构第 {generation} 代（能读到第 {readable} 代），迁移摘要 {digest[:12]} 与记录一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""I37: one judge of where the shipped templates are, what state an installed file is in, and how it is written.

Design §10.4 (task 0daeae48): the template source is answered by
``agent_template_ledger.shipped_tree`` (``agent_template_registry.shipped`` picks the
running package's tree for it), the state of one file under a managed folder by
``managed_paths.inspect`` and ``copy_state``, and every write or delete there goes
through ``managed_paths``. Entries only map those answers to actions. A second judge
is how the same situation came out differently per entry.

A ratchet, not a proof of completeness: the scan covers every Python file of the tree
(``SCANNED``), not a list of known entries, but it knows only the spellings below; a
judge or writer that review or use finds it missed adds a criterion here. Outside the
abstraction modules (``ABSTRACTIONS``) it flags three kinds:

* ``judge``: a link or state primitive (``JUDGE``: lexists, lstat, is_symlink,
  readlink, islink, S_ISLNK, find_link, ..., the ``follow_symlinks`` keyword);
* ``source``: a template source spelling (``SOURCE_NAMES``, an asset name as a path
  segment, ``agents`` right after a ``plugin`` segment);
* ``write``: a write primitive (``WRITE_*``, ``open`` in a writing mode) in a module
  that reaches a managed folder (``MANAGED``: the config folder, the Codex home, a
  project's agents folder, or a call to one of the shared asset installation functions),
  or in a function of any module that such a module calls with a path derived from one
  (reported where the primitive is, with the caller).

A spelling counts however it is reached: an attribute, a bare name, an import alias,
a variable bound to a string (``for name in ("agents", ...)``), a folded string
(``getattr(os, "l" + "stat")``), a module loaded by path. ``EXEMPT`` lists what stays
out for a stated reason and task, per kind; an exemption that no longer matches
anything is an error too, so the list only shrinks.

The entry list in design §10.4 (between the ``DOC_BEGIN`` and ``DOC_END`` markers) is
this scan's output: every function that calls the abstraction, and the exemptions.
A doc that differs is red; ``--write-doc`` regenerates it.

Usage: python3 scripts/check_single_judge.py [--list | --write-doc]
Exit: 0 = clean, 1 = a judge or writer outside the abstraction, a stale exemption,
or a stale entry list.
"""

from __future__ import annotations

import ast
import fnmatch
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SELF = "scripts/check_single_judge.py"  # spells every name as data
SCANNED = ("src/**/*.py", "scripts/**/*.py", "plugin/hooks/**/*.py", "plugin/harness/**/*.py", "install.py")
# managed_paths lives in the hook folder, one copy per hook tree (I1 holds them equal), and the
# package reaches it through its services name (design D8 of docs/atomic-install-design.md).
MANAGED_PATHS = ("plugin/hooks/managed_paths.py", "src/aiteam/hooks/managed_paths.py",
                 "src/aiteam/services/managed_paths.py")
TEMPLATE_LEDGER = "src/aiteam/services/agent_template_ledger.py"
ABSTRACTIONS = frozenset({
    *MANAGED_PATHS,
    TEMPLATE_LEDGER,
    "src/aiteam/services/agent_template_registry.py",
})
DOC = "docs/agent-templates-v2-design.md"
DOC_BEGIN = "<!-- I37 生成，勿手改：python3 scripts/check_single_judge.py --write-doc -->"
DOC_END = "<!-- I37 生成段结束 -->"

JUDGE = frozenset({"lexists", "lstat", "is_symlink", "readlink", "islink", "S_ISLNK", "find_link", "is_junction"})
JUDGE_KEYWORDS = frozenset({"follow_symlinks"})
SOURCE_NAMES = frozenset({"PLUGIN_AGENTS_DIR", "PLUGIN_AGENT_TEMPLATES_DIR", "WHEEL_ASSETS", "LEDGER_RELATIVE",
                          "LEDGER_IN_PLUGIN", "ALIASES_IN_PLUGIN"})
SOURCE_SEGMENTS = frozenset({"agent-template-ledger.json", "agent-template-aliases.json", "_shipped",
                             "agent-templates"})
# Methods that write or delete whatever object they are called on (a Path); ``replace`` and
# ``rename`` only with one positional argument (str.replace takes two).
WRITE_METHODS = frozenset({"write_text", "write_bytes", "unlink", "rmdir", "mkdir", "touch", "symlink_to",
                           "hardlink_to", "chmod", "rename", "replace"})
WRITE_FUNCTIONS = {
    "os": frozenset({"replace", "rename", "renames", "remove", "unlink", "rmdir", "removedirs", "mkdir",
                     "makedirs", "symlink", "link", "chmod", "truncate"}),
    "shutil": frozenset({"copy", "copy2", "copyfile", "copytree", "move", "rmtree", "copymode", "copystat"}),
}
OPENERS = frozenset({"open"})
# What reaches a managed folder: the path section's and the registry's functions, their spellings.
MANAGED = frozenset({"cc_config_dir", "own_cc_config_dir", "codex_home", "cc_main_chain_dir",
                     "user_agents_dir", "writable_user_agents_dir", "template_dirs", "project_agents_dir",
                     "template_sources", "CC_DEFAULT_CONFIG_DIR", "CODEX_DEFAULT_HOME"})
MANAGED_STRINGS = frozenset({"CLAUDE_CONFIG_DIR", "CODEX_HOME"})
MANAGED_SEGMENTS = frozenset({(".claude", "agents"), (".codex", "agents")})
# The abstraction's public functions, by module: what the entry list reports.
_MANAGED_API = frozenset({
    "metadata", "member_metadata", "is_app_execution_alias",
    "inspect", "copy_state", "write_bytes", "copy_file", "backup", "unlink", "remove_empty_dir", "check",
    "describe_link", "group_links", "chain_identity", "physical_root", "signature", "make_root", "make_dir",
    "open_append"})
_LEDGER_INSTALL_API = frozenset({"classify_install_assets", "classify_install_templates", "apply_copies",
                                 "publish_asset"})
API = {
    **dict.fromkeys(MANAGED_PATHS, _MANAGED_API),
    TEMPLATE_LEDGER: _LEDGER_INSTALL_API | {"shipped_tree", "classify", "kept_lines", "copy_action",
                                           "install_asset_group"},
    "src/aiteam/services/agent_template_registry.py": frozenset({
        "shipped", "find_template", "collect_templates", "template_dirs", "template_names", "template_name_index",
        "template_predecessors", "installed_template_status", "plugin_agents_dir", "user_agents_dir",
        "writable_user_agents_dir"}),
}
# The receipt rule (not a judge of files, so not an abstraction module): listed to show its readers.
API["src/aiteam/services/codex_receipt.py"] = frozenset({"parse", "problem"})
SHORT = {"src/aiteam/services/codex_receipt.py": "codex_receipt",
         **dict.fromkeys(MANAGED_PATHS, "managed_paths"),
         TEMPLATE_LEDGER: "ledger",
         "src/aiteam/services/agent_template_registry.py": "registry"}

# (path patterns, outermost functions or "*", kinds) -> reason and task; "|" separates
# alternatives, a pattern is fnmatch's (``*hooks/x.py`` covers the hook copies, kept
# byte-identical by I1). Each row says why it is not a judgment or write of the copies
# this batch manages, and every alternative must still match something.
EXEMPT: dict[tuple[str, str, str], str] = {
    ("*hooks/hook_core.py", "inspect_data_dir|create_data_dir_if_absent|InvocationAudit", "judge|write"):
        "路径段与数据目录（I1 三份逐字节、I30 唯一拼写处）：解析与创建数据目录、调用审计日志，不碰受管副本（5160c89c）",
    ("install.py|scripts/uninstall.py|plugin/hooks/auto_install.py|src/aiteam/api/app.py",
     "main|_tree_size|_purge|remove_data_dirs|_write_install_state|create_app", "judge|write"):
        "数据目录：安装路径与安装状态记录、卸载时的数据目录（大小、旧链接、删除）、"
        "显式 AITEAM_DATA_DIR 的创建（5160c89c）",
    ("*hooks/user_notice.py|*hooks/permission_denied_recovery.py|*hooks/pre_compact_save.py"
     "|*hooks/workflow_reminder.py", "*", "write"):
        "hook 自己在数据目录里的状态文件；配置目录只读来报告会话属于哪个目录（0daeae48 划界）",
    ("*hooks/branch_claim.py", "_replace_if_unchanged", "write"):
        "S5 分支认领账本写在数据目录（os_data_dir）；配置目录只读 sessions 登记判宿主进程死活（3adfedf9）",
    ("src/aiteam/runtime/listeners.py", "_link_target", "judge"):
        "读 /proc 下进程文件描述符的链接目标，找 API 的监听进程，不是受管目录（c064a433）",
    ("src/aiteam/runtime/center.py", "read_registration", "judge"):
        "仅核实本机中心服务的 LaunchAgent 配置是否为普通文件，不读取受管副本（b521604d）",
    ("src/aiteam/runtime/process.py", "spawn", "write"):
        "分离服务的标准错误日志写入数据目录，宿主配置目录只用于构造子进程环境（b521604d）",
    ("src/aiteam/api/codex_launch_binding.py", "_owned_directory|_read_endpoint", "judge"):
        "只读本次显式拉起的临时 Unix 套接字。分别核对目录、Codex 发布的链接及实际套接字的属主和 inode，"
        "与配置目录里的受管副本无关（17666122）",
    ("*hooks/teardown_guard.py", "_link_note|_real_dir|_tally|_describe|_Holdings", "judge"):
        "S4 评估要拆的 worktree 里有什么：软链接不算未保存的工作，被忽略内容按可再生清单归类；"
        "判的是 worktree 内的文件，不是受管目录，只读不写（8fd94cd7）",
    ("src/aiteam/cli/commands/external_exec_cmd.py|src/aiteam/feedback/service.py"
     "|src/aiteam/services/attribution_repair.py", "*", "write"):
        "写数据目录：外部执行的暂存、反馈草稿、归因修复的备份与日志；"
        "Codex home 与配置目录只读（0daeae48 划界）",
    ("scripts/backfill_codex_usage.py|scripts/check_usage_coverage.py|scripts/compute_cc_hook_golden.py"
     "|scripts/compute_codex_golden.py|scripts/redact_codex_fixture.py|scripts/check_install_lifecycle.py",
     "*", "write"):
        "开发与维护工具：写数据库、测试夹具与临时 HOME，Codex home 只读（0daeae48 划界）",
    ("scripts/demo_seed.py", "_replace_target|_build_worktrees|write_transcripts|_write_codex_home|_write_rollout",
     "write"):
        "演示数据：写入只落在开工前自检过的演示沙箱（--db 所在目录）内，即演示库、项目根与工作树、"
        "演示 Codex home 与状态库、Claude 配置目录下的会话记录；建工作树的 git 不读系统与全局配置、"
        "不继承 GIT_* 变量、不跑钩子，作者与提交者固定为演示身份；有一处解析到沙箱外、沙箱包含家目录，"
        "或 --db 是当前生效的 OS 数据库（带 --force 也一样），一律拒绝运行（86bb0463）",
    ("scripts/gen_agent_templates.py|scripts/check_agent_templates.py|scripts/check_project_agents.py"
     "|scripts/check_workflow_assets.py", "*", "source"):
        "生成器与 I23、I33、I35、I36 只读写本仓库自己的模板树，不碰已装面（0daeae48）",
    ("scripts/check_codex_isolation.py|scripts/check_owner_title.py", "*", "judge"):
        "I20、I27 扫本仓库的源码文件，跳过链接（0daeae48）",
    ("src/aiteam/data_dir_migration.py|src/aiteam/diagnostics.py|src/aiteam/cli/commands/paths_cmd.py",
     "*", "judge"): "数据目录的迁移、诊断日志与数据库查找，有自己的链接规则，不是受管目录（5160c89c）",
    ("src/aiteam/assets/process.py|src/aiteam/assets/walk.py", "*", "judge"):
        "资产备份遍历配置目录时只读、遇链接按自己的规则跳过并记账，不写不删副本（b9c2de0f）",
    ("src/aiteam/api/workflow_ingest.py|src/aiteam/services/codex_activity.py"
     "|src/aiteam/services/codex_rollout_usage.py|src/aiteam/services/codex_usage_sources.py"
     "|src/aiteam/services/local_plan_capture.py", "*", "judge"):
        "读会话记录、Codex 会话与计划文件做观测和用量统计，遍历时跳过链接，不判定受管副本（0daeae48 划界）",
}


@dataclass(frozen=True)
class Hit:
    path: str
    line: int
    function: str
    kind: str      # "judge" | "source" | "write"
    what: str
    via: str = ""  # for a write reached from another module: the caller

    def __str__(self) -> str:
        via = f"（经 {self.via} 传入受管路径）" if self.via else ""
        return f"{self.path}:{self.line} {self.function}: {self.kind} {self.what}{via}"


def _files(patterns: Iterable[str]) -> list[str]:
    found: set[str] = set()
    for pattern in patterns:
        found.update(path.relative_to(ROOT).as_posix() for path in ROOT.glob(pattern)
                     if path.is_file() and "__pycache__" not in path.parts)
    return sorted(found)


def _fold(node: ast.AST) -> str | None:
    """A string an expression always is: a constant, or constants joined with ``+``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _fold(node.left), _fold(node.right)
        return left + right if left is not None and right is not None else None
    return None


def _defs(tree: ast.Module) -> list[tuple[str, ast.AST]]:
    """(outermost function or class name, node) for every node; module-level code is ``<module>``."""
    found: list[tuple[str, ast.AST]] = []
    stack: list[tuple[str, ast.AST]] = []
    for node in tree.body:
        named = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        stack.append((node.name if named else "<module>", node))
    while stack:
        outer, node = stack.pop()
        found.append((outer, node))
        stack.extend((outer, child) for child in ast.iter_child_nodes(node))
    return found


@dataclass
class Module:
    """One scanned file: its tree, what its names are bound to, and its top-level functions."""

    path: str
    tree: ast.Module
    modules: dict[str, set[str]] = field(default_factory=dict)     # local name -> module files
    imported: dict[str, tuple[str, str]] = field(default_factory=dict)  # local name -> (file, function)
    stdlib: dict[str, str] = field(default_factory=dict)           # local name -> "os" / "shutil" / "os.path"
    primitives: dict[str, str] = field(default_factory=dict)       # local alias -> primitive it imports
    paths: _Paths | None = None                                    # the path segments its names may hold
    path_calls: set[str] = field(default_factory=set)              # local names of pathlib.Path and the like
    functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = field(default_factory=dict)
    loaders: dict[str, set[str]] = field(default_factory=dict)     # function -> module files it returns
    managed: bool = False
    defs: list[tuple[str, ast.AST]] = field(default_factory=list)  # (outermost function, node), walked once
    by_function: dict[str, list[ast.AST]] = field(default_factory=dict)
    binds: list[ast.AST] = field(default_factory=list)              # the nodes that bind a name

    def __post_init__(self) -> None:
        self.defs = _defs(self.tree)
        for function, node in self.defs:
            self.by_function.setdefault(function, []).append(node)
            if isinstance(node, _BINDS):
                self.binds.append(node)


class Tree:
    """Every scanned module, with names resolved across files."""

    def __init__(self, files: list[str]) -> None:
        self.files = set(files)
        self.modules: dict[str, Module] = {}
        self.errors: list[str] = []
        for relative in files:
            try:
                tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"), filename=relative)
            except (OSError, UnicodeError, SyntaxError) as exc:
                self.errors.append(f"{relative}: 读不了或解析不了（{exc}）")
                continue
            self.modules[relative] = Module(relative, tree)
        for module in self.modules.values():
            self._bind(module)
        for module in self.modules.values():
            self._bind_loaded(module)

    # -- name resolution -------------------------------------------------------------
    def _dotted(self, name: str, module: Module, level: int = 0) -> set[str]:
        """Scanned files a dotted module name may be: the package tree, or a sibling (scripts, hooks)."""
        here = Path(module.path).parent
        if level:
            base = here
            for _ in range(level - 1):
                base = base.parent
            candidates = [base / Path(*name.split(".")) if name else base]
        else:
            candidates = [Path("src", *name.split(".")), here / Path(*name.split("."))]
        found = set()
        for candidate in candidates:
            for spelled in (f"{candidate.as_posix()}.py", f"{candidate.as_posix()}/__init__.py"):
                if spelled in self.files:
                    found.add(spelled)
        return found

    def _by_suffix(self, spelled: str) -> set[str]:
        """Scanned files a path string ending in ``.py`` names (``hooks/hook_core.py``: every copy)."""
        spelled = spelled.lstrip("./")
        return {f for f in self.files if f == spelled or f.endswith("/" + spelled)}

    def _bind(self, module: Module) -> None:
        for node in module.tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                module.functions[node.name] = node
        for _function, node in module.defs:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    local = alias.asname or alias.name.split(".")[0]
                    if alias.name in ("os", "shutil", "os.path", "pathlib", "stat"):
                        module.stdlib[alias.asname or alias.name] = alias.name
                    found = self._dotted(alias.name, module)
                    if found:
                        module.modules.setdefault(local if alias.asname else alias.name, set()).update(found)
            elif isinstance(node, ast.ImportFrom):
                source = node.module or ""
                for alias in node.names:
                    local = alias.asname or alias.name
                    if source in ("os", "shutil", "os.path", "pathlib", "stat"):
                        if alias.name in JUDGE or alias.name in WRITE_FUNCTIONS.get(source, ()):
                            module.primitives[local] = alias.name
                        if alias.name in ("Path", "PurePath", "PurePosixPath", "PureWindowsPath", "join"):
                            module.path_calls.add(local)
                        if alias.name == "path" and source == "os":
                            module.stdlib[local] = "os.path"
                        continue
                    submodule = self._dotted(f"{source}.{alias.name}" if source else alias.name, module, node.level)
                    if submodule:
                        module.modules.setdefault(local, set()).update(submodule)
                        continue
                    for file in self._dotted(source, module, node.level):
                        module.imported[local] = (file, alias.name)
        module.paths = _Paths(module.binds, module.path_calls)

    def _bind_loaded(self, module: Module) -> None:
        """Modules loaded by path: a function whose body names a scanned ``.py`` returns that module."""
        loads = ("spec_from_file_location", "exec", "module_from_spec", "exec_module")
        for name in module.functions:
            body = module.by_function.get(name, [])
            spelled = {value for node in body if (value := _fold(node)) and value.endswith(".py")}
            found = set().union(*(self._by_suffix(value) for value in spelled)) if spelled else set()
            if found and any(isinstance(node, ast.Call) and _callee_name(node) in loads for node in body):
                module.loaders[name] = found
        for _round in range(2):  # a name bound to a name bound to a loaded module
            for node in module.binds:
                if not isinstance(node, ast.Assign):
                    continue
                found = self.value_modules(module, node.value)
                if not found and isinstance(node.value, ast.Call):
                    spelled = [v for arg in node.value.args if (v := _fold(arg)) and v.endswith(".py")]
                    found = set().union(*(self._by_suffix(v) for v in spelled)) if spelled else set()
                for target in node.targets:
                    if found and isinstance(target, ast.Name):
                        module.modules.setdefault(target.id, set()).update(found)

    def call_modules(self, module: Module, call: ast.Call) -> set[str]:
        """The modules a call returns when it is a loader (``_hook_core()``, ``_installer()._hook_core()``)."""
        func = call.func
        if isinstance(func, ast.Name):
            return set(module.loaders.get(func.id, ()))
        if isinstance(func, ast.Attribute):
            found = set()
            for file in self.value_modules(module, func.value):
                found |= self.modules[file].loaders.get(func.attr, set()) if file in self.modules else set()
            return found
        return set()

    def value_modules(self, module: Module, node: ast.AST) -> set[str]:
        """The scanned modules an expression may be."""
        if isinstance(node, ast.Name):
            return set(module.modules.get(node.id, ()))
        if isinstance(node, ast.Attribute):
            found = set()
            for file in self.value_modules(module, node.value):
                if file in self.modules:
                    owner = self.modules[file]
                    found |= self._dotted(node.attr, owner) | owner.modules.get(node.attr, set())
            return found
        if isinstance(node, ast.Call):
            return self.call_modules(module, node)
        return set()

    def callee(self, module: Module, call: ast.Call) -> list[tuple[str, str]]:
        """(file, function) a call may reach in the scanned tree."""
        func = call.func
        if isinstance(func, ast.Name):
            if func.id in module.imported:
                return [module.imported[func.id]]
            if func.id in module.functions:
                return [(module.path, func.id)]
            return []
        if isinstance(func, ast.Attribute):
            return [(file, func.attr) for file in self.value_modules(module, func.value)]
        return []


def _callee_name(call: ast.Call) -> str:
    func = call.func
    return func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""


class _Paths:
    """The path segments a module's expressions may spell (flow-insensitive, every scope at once).

    ``bound`` maps a name to the last segments it may hold, ``^name`` to the first ones,
    and ``*name`` to what iterating it yields: ``DIRS = ("agents", "commands")`` then
    ``for d in DIRS`` binds ``d`` to both. ``calls`` are the names that build a path
    (``Path`` and its import aliases, ``joinpath``, ``os.path.join``).
    """

    def __init__(self, binds: list[ast.AST], calls: set[str]) -> None:
        self.calls = calls | {"Path", "PurePath", "PurePosixPath", "joinpath", "join"}
        self.bound: dict[str, set[str]] = {}
        for _round in range(3):  # names bound through names: a few rounds reach the fixed point in practice
            for node in binds:
                self._bind(node)

    def _bind(self, node: ast.AST) -> None:
        targets: list[ast.AST] = []
        value: ast.AST | None = None
        iterated: set[str] = set()
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        elif isinstance(node, (ast.For, ast.comprehension)):
            targets, iterated = [node.target], self.iterated(node.iter)
        for target in (t for t in targets if isinstance(t, ast.Name)):
            name = target.id
            if value is not None:
                self.bound.setdefault(name, set()).update(self.last(value) - {name})
                self.bound.setdefault(f"^{name}", set()).update(self.first(value) - {name})
                self.bound.setdefault(f"*{name}", set()).update(self.iterated(value))
            self.bound.setdefault(name, set()).update(iterated)
            self.bound.setdefault(f"^{name}", set()).update(iterated)

    def builds(self, node: ast.AST) -> bool:
        return isinstance(node, ast.Call) and _callee_name(node) in self.calls

    def last(self, node: ast.AST) -> set[str]:
        """The last segment an expression may spell: a string's last part, a variable's or attribute's name."""
        value = _fold(node)
        if value is not None:
            return {value.rstrip("/").rsplit("/", 1)[-1]}
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            return self.last(node.right)
        if isinstance(node, ast.Name):
            return {node.id, *self.bound.get(node.id, ())}
        if isinstance(node, ast.Attribute):
            return {node.attr}
        return self.last(node.args[-1]) if self.builds(node) and node.args else set()

    def first(self, node: ast.AST) -> set[str]:
        """The first segment an expression may spell (``Path("harness") / "codex"`` starts with ``harness``)."""
        value = _fold(node)
        if value is not None:
            return {value.lstrip("/").split("/", 1)[0]}
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            return self.first(node.left)
        if isinstance(node, ast.Name):
            return {node.id, *self.bound.get(f"^{node.id}", ())}
        if isinstance(node, ast.Attribute):
            return {node.attr}
        return self.first(node.args[0]) if self.builds(node) and node.args else set()

    def iterated(self, node: ast.AST) -> set[str]:
        """The strings a ``for`` may bind from a tuple, list or set of strings (or a name bound to one)."""
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            return {value for element in node.elts if (value := _fold(element)) is not None}
        return set(self.bound.get(f"*{node.id}", ())) if isinstance(node, ast.Name) else set()

    def joins(self, node: ast.AST) -> Iterator[tuple[str, str]]:
        """(segment, the segment after it) for every pair of segments a path join in ``node`` puts together."""
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            operands = [(self.last(node.left), node.right)]
        elif self.builds(node):
            operands = [(self.last(node.args[i - 1]) if i else set(), arg) for i, arg in enumerate(node.args)]
        else:
            return
        for previous, operand in operands:
            value = _fold(operand)
            chain = [part for part in value.split("/") if part] if value is not None else []
            heads = chain[:1] if value is not None else sorted(self.first(operand))
            yield from ((before, head) for head in heads for before in sorted(previous or {""}))
            yield from zip(chain, chain[1:])


def _plugin_like(segment: str) -> bool:
    """A segment that names the shipped plugin tree: ``plugin`` or a variable or attribute named after it."""
    lowered = segment.lower().strip("_")
    return lowered.endswith("plugin") or lowered in ("plugin_dir", "plugin_root", "plugins_dir")


class _Scan:
    """Every judge, source spelling and write in one module (writes count only where a managed path is reached)."""

    def __init__(self, tree: Tree, module: Module) -> None:
        self.tree, self.module = tree, module
        self.hits: list[Hit] = []
        self.writes: list[Hit] = []
        self.managed = False
        self._function = "<module>"

    def scan(self) -> None:
        for function, node in self.module.defs:
            self._function = function
            self.visit(node)

    def scan_function(self, name: str) -> None:
        self._function = name
        for node in self.module.by_function.get(name, []):
            self.visit(node)

    def _hit(self, node: ast.AST, kind: str, what: str) -> None:
        hit = Hit(self.module.path, getattr(node, "lineno", 0), self._function, kind, what)
        (self.writes if kind == "write" else self.hits).append(hit)

    def _name(self, node: ast.AST, spelled: str, name: str) -> None:
        """One spelling of ``name`` (an attribute, a bare name, an import, a string)."""
        if name in JUDGE or self.module.primitives.get(name) in JUDGE:
            self._hit(node, "judge", spelled)
        if name in SOURCE_NAMES:
            self._hit(node, "source", spelled)
        if name in MANAGED or name in MANAGED_STRINGS and spelled.startswith('"'):
            self.managed = True

    def visit(self, node: ast.AST) -> None:
        if isinstance(node, ast.Attribute):
            self._name(node, f".{node.attr}", node.attr)
        elif isinstance(node, ast.Name):
            self._name(node, node.id, node.id)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                self._name(node, f"import {alias.name}" + (f" as {alias.asname}" if alias.asname else ""), alias.name)
        elif isinstance(node, ast.keyword) and node.arg in JUDGE_KEYWORDS:
            self._hit(node.value, "judge", f"{node.arg}=")
        elif isinstance(node, (ast.Constant, ast.BinOp)) and (value := _fold(node)) is not None:
            self._name(node, f'"{value}"', value)
        if isinstance(node, ast.Call):
            self._call(node)
        for before, part in self.module.paths.joins(node):
            if (before, part) in MANAGED_SEGMENTS:
                self.managed = True
            if part in SOURCE_SEGMENTS or (part == "agents" and _plugin_like(before)):
                self._hit(node, "source", f'path segment "{part}"')
                break

    def _call(self, call: ast.Call) -> None:
        module, func = self.module, call.func
        name = _callee_name(call)
        receiver = func.value if isinstance(func, ast.Attribute) else None
        if receiver is not None and (owners := self.tree.value_modules(module, receiver)) and owners <= ABSTRACTIONS:
            return  # managed_paths.write_bytes and the like: the abstraction itself
        stdlib = module.stdlib.get(receiver.id) if isinstance(receiver, ast.Name) else None
        if isinstance(func, ast.Name) and module.primitives.get(name) and module.primitives[name] not in JUDGE:
            self._hit(call, "write", f"{module.primitives[name]}()")
        elif stdlib in WRITE_FUNCTIONS and name in WRITE_FUNCTIONS[stdlib]:
            self._hit(call, "write", f"{stdlib}.{name}()")
        elif isinstance(func, ast.Attribute) and name in WRITE_METHODS and stdlib is None:
            if name not in ("replace", "rename") or (len(call.args) == 1 and not call.keywords):
                self._hit(call, "write", f".{name}()")
        elif name in OPENERS and (mode := _writing_mode(call, stdlib)):
            self._hit(call, "write", f"{name}(…, {mode!r})")
        if name == "getattr" and len(call.args) >= 2 and (value := _fold(call.args[1])) is not None \
                and (value in WRITE_METHODS or any(value in names for names in WRITE_FUNCTIONS.values())):
            self._hit(call, "write", f'getattr(…, "{value}")')


def _writing_mode(call: ast.Call, stdlib: str | None) -> str:
    """The mode of an ``open`` that writes ("" when it only reads); ``os.open`` by its flags."""
    if stdlib == "os":
        flags = ast.unparse(call.args[1]) if len(call.args) > 1 else ""
        return "O_WRONLY" if any(flag in flags for flag in ("O_WRONLY", "O_RDWR", "O_CREAT", "O_TRUNC")) else ""
    method = isinstance(call.func, ast.Attribute)  # Path.open(mode); anything else's open(url) only reads
    mode_node = call.args[0 if method else 1] if len(call.args) > (0 if method else 1) else None
    for keyword in call.keywords:
        if keyword.arg == "mode":
            mode_node = keyword.value
    if mode_node is None:
        return ""
    mode = _fold(mode_node)
    if mode is None:  # a mode that is not a constant may write: open(path, mode)
        return "" if method and not any(k.arg == "mode" for k in call.keywords) else "?"
    return mode if any(flag in mode for flag in "wax+") else ""


_BINDS = (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr, ast.For, ast.comprehension, ast.withitem)


def _bound_from(node: ast.AST) -> tuple[ast.AST | None, list[ast.AST]]:
    """(the value, the targets) of a node that binds names; (None, []) for any other node."""
    if isinstance(node, ast.Assign):
        return node.value, node.targets
    if isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)) and node.value is not None:
        return node.value, [node.target]
    if isinstance(node, (ast.For, ast.comprehension)):
        return node.iter, [node.target]
    if isinstance(node, ast.withitem) and node.optional_vars is not None:
        return node.context_expr, [node.optional_vars]
    return None, []


def _derived(binds: list[ast.AST], seeds: set[str]) -> set[str]:
    """Names (bound by ``binds``) that may hold a managed path: the seeds and what is assigned from them."""
    derived = set(seeds)
    for _round in range(4):
        before = len(derived)
        for node in binds:
            value, targets = _bound_from(node)
            if value is not None and _mentions(value, derived):
                for target in targets:
                    derived.update(n.id for n in ast.walk(target) if isinstance(n, ast.Name))
        if len(derived) == before:
            break
    return derived


def _mentions(node: ast.AST, names: set[str]) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and child.id in names:
            return True
        if isinstance(child, ast.Attribute) and child.attr in MANAGED:
            return True
        if isinstance(child, ast.Constant) and child.value in MANAGED_STRINGS:
            return True
    return False


def _parameters(function: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    args = function.args
    return [a.arg for a in (*args.posonlyargs, *args.args)]


def _receiving(call: ast.Call, function: ast.FunctionDef | ast.AsyncFunctionDef, derived: set[str]) -> set[str]:
    """The parameters of ``function`` that ``call`` passes a managed path to."""
    names = _parameters(function)
    received = {names[i] for i, arg in enumerate(call.args) if i < len(names) and _mentions(arg, derived)}
    keywords = {a.arg for a in (*function.args.args, *function.args.kwonlyargs, *function.args.posonlyargs)}
    received |= {k.arg for k in call.keywords if k.arg in keywords and _mentions(k.value, derived)}
    return received


def scan() -> tuple[list[Hit], list[str], list[str], dict[str, dict[str, set[str]]]]:
    """(hits, stale exemptions, errors, entries: file -> function -> abstraction calls)."""
    tree = Tree([f for f in _files(SCANNED) if f != SELF])
    hits: list[Hit] = []
    entries: dict[str, dict[str, set[str]]] = {}
    for path, module in tree.modules.items():
        if path in ABSTRACTIONS:
            continue
        visitor = _Scan(tree, module)
        visitor.scan()
        module.managed = visitor.managed
        hits += visitor.hits
        for function, node in module.defs:
            if isinstance(node, ast.Call):
                for file, name in tree.callee(module, node):
                    if file == TEMPLATE_LEDGER and name in _LEDGER_INSTALL_API:
                        module.managed = True  # these entry points take a Claude Code config folder
                    if name in API.get(file, ()) and file != path:
                        entries.setdefault(path, {}).setdefault(function, set()).add(f"{SHORT[file]}.{name}")
        if module.managed:
            hits += visitor.writes
    hits += _indirect_writes(tree)
    used: set[tuple[tuple[str, str, str], int, str]] = set()
    kept: list[Hit] = []
    for hit in sorted(set(hits), key=lambda h: (h.path, h.line, h.kind, h.what)):
        matched = [(key, alternatives) for key in EXEMPT if (alternatives := _exempting(key, hit))]
        if not matched:
            kept.append(hit)
        for key, alternatives in matched:
            used.update((key, index, alternative) for index, alternative in enumerate(alternatives))
    stale = [f"{key[0]} {key[1]} {key[2]}: 豁免里的 {alternative} 不再命中，删掉它（{EXEMPT[key]}）"
             for key in EXEMPT for index, field_ in enumerate(key) for alternative in field_.split("|")
             if alternative != "*" and (key, index, alternative) not in used]
    return kept, stale, tree.errors, entries


def _exempting(key: tuple[str, str, str], hit: Hit) -> tuple[str, str, str] | None:
    """The alternatives of an exemption row that cover ``hit`` (pattern, function, kind); None when it does not."""
    patterns, functions, kinds = (part.split("|") for part in key)
    pattern = next((p for p in patterns if fnmatch.fnmatch(hit.path, p)), None)
    function = "*" if functions == ["*"] else hit.function if hit.function in functions else None
    kind = hit.kind if hit.kind in kinds else None
    return (pattern, function, kind) if pattern and function and kind else None


def _indirect_writes(tree: Tree) -> list[Hit]:
    """Writes in functions of other modules that a managed module (or such a function) passes a managed path to."""
    queue: list[tuple[str, str, set[str], str]] = []  # (file, function, tainted parameters, caller)
    for path, module in tree.modules.items():
        if not module.managed or path in ABSTRACTIONS:
            continue
        derived = _derived(module.binds, set(MANAGED))
        for function, node in module.defs:
            if isinstance(node, ast.Call):
                for file, name in tree.callee(module, node):
                    queue += _taint(tree, file, name, node, derived, f"{path}:{node.lineno} {function}")
    seen: set[tuple[str, str]] = set()
    found: list[Hit] = []
    while queue:
        file, name, params, caller = queue.pop()
        if (file, name) in seen:
            continue
        seen.add((file, name))
        target = tree.modules[file]
        body = target.by_function.get(name, [])
        derived = _derived([node for node in body if isinstance(node, _BINDS)], params)
        if not target.managed:
            visitor = _Scan(tree, target)
            visitor.scan_function(name)
            for hit in visitor.writes:
                found.append(Hit(hit.path, hit.line, name, "write", hit.what, caller))
        for node in body:
            if isinstance(node, ast.Call):
                for callee_file, callee in tree.callee(target, node):
                    queue += _taint(tree, callee_file, callee, node, derived, f"{file}:{node.lineno} {name}")
    return found


def _taint(tree: Tree, file: str, name: str, call: ast.Call, derived: set[str], caller: str) -> list:
    if file in ABSTRACTIONS or file not in tree.modules or name not in tree.modules[file].functions:
        return []
    function = tree.modules[file].functions[name]
    params = _receiving(call, function, derived)
    return [(file, name, params, caller)] if params else []


def entry_doc(entries: dict[str, dict[str, set[str]]]) -> str:
    """The §10.4 entry list: every function outside the abstraction that calls it, then the exemptions."""
    lines = [DOC_BEGIN, "", "| 模块 | 函数（经抽象的哪些函数） |", "|---|---|"]
    for path in sorted(entries):
        calls = "；".join(f"`{function}`（{'、'.join(sorted(entries[path][function]))}）"
                         for function in sorted(entries[path]))
        lines.append(f"| `{path}` | {calls} |")
    lines += ["", "豁免（I37 判红之外，各写明为什么不是本批的判定或写入）：", "",
              "| 位置 | 函数 | 类别 | 原因（任务） |", "|---|---|---|---|"]
    for (patterns, functions, kinds), reason in EXEMPT.items():
        where = "整个文件" if functions == "*" else _code(functions)
        lines.append(f"| {_code(patterns)} | {where} | {kinds.replace('|', '、')} | {reason} |")
    return "\n".join([*lines, "", DOC_END])


def _code(alternatives: str) -> str:
    return "、".join(f"`{alternative}`" for alternative in alternatives.split("|"))


def _doc_block(text: str) -> str | None:
    start, end = text.find(DOC_BEGIN), text.find(DOC_END)
    return text[start:end + len(DOC_END)] if start != -1 and end > start else None


def main(argv: list[str]) -> int:
    hits, stale, errors, entries = scan()
    generated = entry_doc(entries)
    doc = ROOT / DOC
    text = doc.read_text(encoding="utf-8") if doc.is_file() else ""
    current = _doc_block(text)
    if "--write-doc" in argv and current is not None:
        doc.write_text(text.replace(current, generated), encoding="utf-8")
        current = generated
    problems = [*errors, *map(str, hits), *stale]
    if current != generated:
        problems.append(f"{DOC} §10.4 的入口清单与扫描结果不同（运行 python3 {SELF} --write-doc 重新生成）")
    if problems:
        print("在抽象模块之外解析模板来源、判定文件状态或往受管目录写（改经 agent_template_ledger.shipped_tree、"
              "managed_paths.inspect、copy_state 与写入函数，设计 §10.4）:")
        print("\n".join(f"  - {line}" for line in problems))
        return 1
    if "--list" in argv:
        print(generated)
    functions = sum(len(f) for f in entries.values())
    print(f"扫描 {len(_files(SCANNED)) - 1} 个文件；经抽象的入口 {functions} 个函数（{len(entries)} 个模块），"
          f"豁免 {len(EXEMPT)} 项")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

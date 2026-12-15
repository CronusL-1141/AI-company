#!/usr/bin/env python3
"""Check the session launch boundary in tracked and untracked Python files.

See docs/session-launch-design.md, section 3.14. The checker reads product
source using the Python AST. Command quoting and runtime values are covered
by the launch tests with stand-in executables.
Usage: python3 scripts/check_session_launch.py [--root REPOSITORY]
"""

from __future__ import annotations

import argparse
import ast
import os
import subprocess
import sys
from pathlib import Path

import check_session_terminal as desktop

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from aiteam.paths import CC_DEFAULT_GLOBAL_CONFIG  # noqa: E402

PACKAGE = desktop.PACKAGE
MODULE = "aiteam.api.session_launch"
ROUTE = "src/aiteam/api/routes/session_launch.py"
ENTRY = MODULE + ".launch"
ENTRY_FILE = PACKAGE + "__init__.py"
WINDOWS = PACKAGE + "windows.py"
HOST_SCRIPT = PACKAGE + "launch_script.py"
FILES = PACKAGE + "files.py"
SOURCES = PACKAGE + "sources.py"
MAINTENANCE = {
    "src/aiteam/api/deps.py": {
        "files", "files.cleanup_expired", "service", "service.drain",
        "settings", "settings.start", "settings.unavailable_reason",
    },
    "src/aiteam/api/codex_launch_binding.py": {"codex_transport.codex_launch_socket"},
    "src/aiteam/api/launch_arrivals.py": {"files.cleanup_launch"},
    "src/aiteam/services/notices/detectors/session_launch_intro.py": {
        "settings", "settings.agent_enabled", "settings.unavailable_reason",
    },
}
EXEC = "asyncio.create_subprocess_exec"
HOST_FLAGS = {"--no-daemon", "-m", "--model", "--session-id", "--listen", "--remote", "-C"}
HOST_TRANSPORT_SHAPES = {("app-server", "--listen"), ("app-server", "--help"), ("--remote", "-C")}
WINDOW_FLAGS = {"--json", "--worktree", "--title", "--command", "--focus", "-a", "-g"}
SCRIPT_FLAGS = {"--", "--help"}
WINDOW_ENV_NAMES = {"HOME", "USER", "LOGNAME", "SHELL", "LANG", "TMPDIR"}
BACKGROUND = {"threading", "sched", "multiprocessing", "subprocess", "concurrent"}
HOST_CONFIG = {Path(CC_DEFAULT_GLOBAL_CONFIG).name, "config.toml", "hasTrustDialogAccepted", "trust_level"}
ORCA_COMMANDS = {
    ("status", "--json"),
    ("repo", "list", "--json"),
    ("terminal", "create", "--worktree", None, "--title", None, "--command", None, "--json"),
}
FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)


def python_files(root: Path) -> list[Path]:
    names = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=root, check=True, stdout=subprocess.PIPE,
    ).stdout
    files = set()
    for name in names.split(b"\0"):
        path = Path(os.fsdecode(name))
        if path.suffix == ".py" and not {"tests", ".worktrees"}.intersection(path.parts):
            files.add(path)
    return sorted(files)


def imported_names(path: str, node: ast.Import | ast.ImportFrom) -> dict[str, str]:
    """Resolve names from import statements, including relative imports."""
    if isinstance(node, ast.Import):
        return {alias.asname or alias.name.split(".")[0]:
                alias.name if alias.asname else alias.name.split(".")[0] for alias in node.names}
    base = node.module or ""
    if node.level:
        parts = path.removeprefix("src/").split("/")[:-node.level]
        base = ".".join([*parts, base] if base else parts)
    return {alias.asname or alias.name: f"{base}.{alias.name}" for alias in node.names}


def name_of(node: ast.AST, imports: dict[str, str]) -> str:
    if isinstance(node, ast.Name):
        return imports.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        prefix = name_of(node.value, imports)
        return f"{prefix}.{node.attr}" if prefix else ""
    return ""


def in_launch_package(name: str) -> bool:
    return name == MODULE or name.startswith(MODULE + ".")


def literal(node: ast.AST | None) -> object:
    return node.value if isinstance(node, ast.Constant) else None


def argument(call: ast.Call, name: str, position: int) -> ast.expr | None:
    keyword = next((kw.value for kw in call.keywords if kw.arg == name), None)
    if keyword is not None:
        return keyword
    return call.args[position] if len(call.args) > position else None


class Source:
    """The imports, callable scopes and simple assignments in one module."""

    def __init__(self, path: str, tree: ast.Module, problems: list[str]) -> None:
        self.path = path
        self.tree = tree
        self.problems = problems
        self.nodes = list(ast.walk(tree))
        self.parents = {child: node for node in self.nodes for child in ast.iter_child_nodes(node)}
        self.imports = {
            name: target for node in self.nodes if isinstance(node, (ast.Import, ast.ImportFrom))
            for name, target in imported_names(path, node).items()
        }
        self.calls = [node for node in self.nodes if isinstance(node, ast.Call)]

    def report(self, rule: int, node: ast.AST, message: str) -> None:
        location = f":{node.lineno}" if hasattr(node, "lineno") else ""
        self.problems.append(f"{self.path}{location} [{rule}] {message}")

    def name(self, node: ast.AST | None) -> str:
        return name_of(node, self.imports) if node is not None else ""

    def scope(self, node: ast.AST) -> ast.AST:
        while node in self.parents:
            node = self.parents[node]
            if isinstance(node, FUNCTION):
                return node
        return self.tree

    def function(self, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
        matches = [node for node in self.tree.body if isinstance(node, FUNCTION) and node.name == name]
        return matches[0] if len(matches) == 1 else None

    def callers(self, name: str) -> list[ast.Call]:
        return [call for call in self.calls if self.name(call.func) == name]

    def binding(self, name: str, scope: ast.AST) -> ast.expr | None:
        stores = [node for node in self.nodes if isinstance(node, ast.Name)
                  and isinstance(node.ctx, ast.Store) and node.id == name and self.scope(node) is scope]
        if len(stores) != 1:
            return None
        assignment = self.parents[stores[0]]
        if isinstance(assignment, (ast.Assign, ast.AnnAssign)):
            return assignment.value
        return None

    def value(self, node: ast.expr | None, scope: ast.AST) -> ast.expr | None:
        """Unwrap a locally named value, stopping at a parameter or other expression."""
        visited = set()
        while isinstance(node, ast.Name) and node.id not in visited:
            visited.add(node.id)
            value = self.binding(node.id, scope)
            if value is None:
                break
            node = value
        return node

    def returns(self, scope: ast.AST) -> list[ast.expr]:
        return [node.value for node in self.nodes if isinstance(node, ast.Return)
                and node.value is not None and self.scope(node) is scope]


def check_package(source: Source) -> None:
    host_builder = host_arguments(source) if source.path == HOST_SCRIPT else None
    flags = HOST_FLAGS | WINDOW_FLAGS | SCRIPT_FLAGS | desktop.PLATFORM_FLAGS.get(source.path, set())
    for binding, name in source.imports.items():
        allowed_process_import = (
            source.path in desktop.PROCESS_BINDINGS
            and (name == "subprocess" or name in desktop.PROCESS_BINDINGS[source.path])
        )
        if not allowed_process_import and (name.split(".")[0] in BACKGROUND or binding in BACKGROUND):
            source.report(4, source.tree, f"拉起包不得导入后台执行模块 {name}")
        if name == "aiteam.api.wake_push" or name.startswith("aiteam.api.wake_push."):
            source.report(3, source.tree, f"拉起包不得导入推送包：{name}")
        if name == MODULE + ".windows._run":
            source.report(1, source.tree, "一次性进程执行器只许在 windows.py 内调用")
    for node in source.nodes:
        if isinstance(node, ast.While) or (
            source.name(node) == "asyncio.sleep" and not desktop.permitted_sleep(source, node)
        ):
            source.report(4, node, "拉起包不得使用 while 或 asyncio.sleep")
        value = literal(node)
        if isinstance(value, str):
            if any(text in value for text in HOST_CONFIG):
                source.report(5, node, f"拉起包不得接触宿主配置或信任项 {value!r}")
            if value.startswith("-") and value != "-" and value not in flags:
                source.report(2, node, f"未登记的命令参数字面量 {value!r}")
            if value in HOST_FLAGS and source.scope(node) is not host_builder:
                source.report(2, node, "宿主开关只许在唯一的宿主参数构造函数中声明")
    for call in source.calls:
        name = source.name(call.func)
        if name.rsplit(".", 1)[-1] in {"create_task", "ensure_future", "call_later", "call_at"}:
            source.report(4, call, "拉起包不得创建后台任务或调度重复执行")
        if name == "launch" or (in_launch_package(name) and name.endswith(".launch")):
            source.report(3, call, "只有拉起路由可调用 launch()")
        if name.startswith(("os.exec", "os.spawn", "os.posix_spawn")) or name in {
            "os.system", "os.popen", "os.startfile", "pty.spawn",
        }:
            source.report(1, call, f"一次性子进程只许通过 {EXEC} 创建：{name}")
        if name != EXEC and name.split(".")[-1] in {"create_subprocess_exec", "create_subprocess_shell"}:
            source.report(1, call, f"子进程必须通过 {EXEC} 创建：{name}")
        if name == EXEC and source.path != WINDOWS:
            source.report(1, call, f"{EXEC} 只许出现在 {WINDOWS}")
    check_environment(source)
    desktop.check_process_references(source)


def check_environment(source: Source) -> None:
    builder = source.function("_window_env")
    for node in source.nodes:
        if source.name(node) != "os.environ" or desktop.permitted_environment(source, node):
            continue
        parent = source.parents[node]
        if source.scope(node) is not builder:
            if isinstance(parent, ast.Subscript) and parent.value is node and isinstance(parent.ctx, ast.Load):
                continue
            if isinstance(parent, ast.Attribute) and parent.attr == "get":
                continue
        if isinstance(parent, ast.Attribute) and parent.attr == "items":
            call = source.parents.get(parent)
            generator = source.parents.get(call)
            if (isinstance(call, ast.Call) and isinstance(generator, ast.comprehension)
                    and generator.iter is call and window_env_filter(source, generator)
                    and source.scope(node) is builder):
                continue
        source.report(1, node, "不得传递或复制整份 os.environ")

    if source.path == WINDOWS:
        check_window_environment(source, builder)


def check_window_environment(source: Source, builder: ast.AST | None) -> None:
    returns = source.returns(builder) if builder is not None else []
    env = returns[0] if len(returns) == 1 else None
    value = source.value(env, builder)
    if (not isinstance(env, ast.Name) or not isinstance(value, ast.DictComp)
            or len(value.generators) != 1 or not window_env_filter(source, value.generators[0])):
        source.report(1, builder or source.tree, "_window_env() 须返回按白名单筛出的环境字典")
        return
    for node in source.nodes:
        if (not isinstance(node, ast.Name) or node.id != env.id or not isinstance(node.ctx, ast.Load)
                or source.scope(node) is not builder or node is env):
            continue
        parent = source.parents[node]
        if (not isinstance(parent, ast.Subscript) or not isinstance(parent.ctx, ast.Store)
                or literal(parent.slice) != "PATH"):
            source.report(1, node, "窗口环境字典只许补充 PATH")


def window_env_filter(source: Source, generator: ast.comprehension) -> bool:
    """Check the explicit keys and locale prefix in the environment filter."""
    target = generator.target
    if not isinstance(target, ast.Tuple) or len(target.elts) != 2 or len(generator.ifs) != 1:
        return False
    key, value = map(source.name, target.elts)
    result = source.parents[generator]
    if not (key and value and isinstance(result, ast.DictComp) and len(result.generators) == 1
            and source.name(result.key) == key and source.name(result.value) == value):
        return False
    conditions = generator.ifs[0]
    if not isinstance(conditions, ast.BoolOp) or not isinstance(conditions.op, ast.Or):
        return False
    allowed, locale = False, False
    for test in conditions.values:
        if (isinstance(test, ast.Compare) and source.name(test.left) == key
                and len(test.ops) == 1 and isinstance(test.ops[0], ast.In)):
            names = source.value(test.comparators[0], source.tree)
            if is_call(source, names, "frozenset") and len(names.args) == 1:
                names = names.args[0]
            allowed = (isinstance(names, (ast.Set, ast.Tuple, ast.List))
                       and {literal(item) for item in names.elts} == WINDOW_ENV_NAMES)
        elif (isinstance(test, ast.Call) and source.name(test.func) == f"{key}.startswith"
              and len(test.args) == 1 and literal(test.args[0]) == "LC_" and not test.keywords):
            locale = True
    return len(conditions.values) == 2 and allowed and locale


def lookup_program(source: Source, value: ast.expr | None, scope: ast.AST,
                   visited: frozenset[ast.AST] = frozenset()) -> str | None:
    """Follow a local program lookup, including a same-file probe parameter."""
    value = source.value(value, scope)
    if isinstance(value, ast.Await):
        value = value.value
    if isinstance(value, ast.Call):
        name = source.name(value.func)
        if name == "str" and len(value.args) == 1:
            return lookup_program(source, value.args[0], scope, visited)
        if name == "asyncio.to_thread" and value.args:
            name = source.name(value.args[0])
        return {"_find_orca": "orca", "_find_open": "open"}.get(name)
    if not isinstance(value, ast.Name) or not isinstance(scope, FUNCTION) or scope in visited:
        return None
    params = scope.args.posonlyargs + scope.args.args + scope.args.kwonlyargs
    positions = {param.arg: offset for offset, param in enumerate(params)}
    callers = source.callers(scope.name) if value.id in positions else []
    results = {
        lookup_program(source, argument(call, value.id, positions[value.id]),
                       source.scope(call), visited | {scope})
        for call in callers
    }
    return results.pop() if len(results) == 1 else None


def check_lookup(source: Source, function: str, program: str) -> None:
    finder = source.function(function)
    found = []
    for returned in source.returns(finder) if finder is not None else []:
        values = (returned.body, returned.orelse) if isinstance(returned, ast.IfExp) else (returned,)
        for value in values:
            value = source.value(value, finder)
            if isinstance(value, ast.Constant) and value.value is None:
                continue
            if not isinstance(value, ast.Call) or not value.args:
                found.append(False)
                continue
            name, first = source.name(value.func), literal(value.args[0])
            if program == "orca":
                found.append(name == "aiteam.executables.find" and first == "orca" and len(value.args) == 1
                             and all(item.arg == "candidates" for item in value.keywords))
            else:
                found.append(name == "pathlib.Path" and first == "/usr/bin/open")
    if not found or not all(found):
        source.report(1, finder or source.tree, f"{function}() 须只从已登记的 {program} 查找结果返回程序")


def command_list(source: Source, call: ast.Call) -> list[ast.expr] | None:
    argv = argument(call, "argv", 0)
    scope = source.scope(call)
    value = source.value(argv, scope)
    if not isinstance(value, ast.List) or not value.elts:
        return None
    if not isinstance(argv, ast.Name):
        return value.elts
    # Only a local, pre-call append can extend the list. Other uses could mutate it.
    additions = []
    for node in source.nodes:
        if not (isinstance(node, ast.Name) and source.scope(node) is scope and node.id == argv.id
                and isinstance(node.ctx, ast.Load) and node is not argv):
            continue
        method = source.parents.get(node)
        append = source.parents.get(method)
        if (not isinstance(method, ast.Attribute) or method.attr != "append"
                or not isinstance(append, ast.Call) or len(append.args) != 1
                or append.keywords or append.lineno >= call.lineno):
            return None
        additions.append(append)
    return [*value.elts, *(append.args[0] for append in sorted(additions, key=lambda node: node.lineno))]


def timeout_is_literal(source: Source, seconds: ast.expr | None, scope: ast.AST, cap: int) -> bool:
    if not isinstance(seconds, ast.Name) or source.value(seconds, scope) is not seconds:
        return False
    value = literal(source.binding(seconds.id, source.tree))
    return type(value) in (int, float) and 0 < value <= cap


def check_window_calls(source: Source) -> None:
    runner = source.function("_run")
    execs = source.callers(EXEC)
    if len(execs) != 1 or runner is None:
        source.report(1, source.tree, f"须在 _run() 中恰好一次调用 {EXEC}")
        return
    call = execs[0]
    env = next((kw.value for kw in call.keywords if kw.arg == "env"), None)
    if (source.scope(call) is not runner or len(call.args) != 1
            or not isinstance(call.args[0], ast.Starred) or source.name(call.args[0].value) != "argv"
            or not isinstance(env, ast.Call) or source.name(env.func) != "_window_env"
            or env.args or env.keywords or any(kw.arg in (None, "shell", "executable") for kw in call.keywords)):
        source.report(1, call, f"须以 {EXEC}(*argv, env=_window_env()) 执行列表，禁止 shell 或替换程序")
    for node in source.nodes:
        if source.name(node) not in {"_run", EXEC}:
            continue
        parent = source.parents[node]
        if not isinstance(parent, ast.Call) or parent.func is not node:
            source.report(1, node, "执行器只许直接调用")
    checked_timeouts = [item for item in source.callers("asyncio.wait_for")
                        if source.scope(item) is runner and source.name(argument(item, "timeout", 1)) == "timeout"]
    if not checked_timeouts:
        source.report(4, runner, "_run() 必须以传入的超时约束子进程")
    for name, param, position, cap in (("asyncio.wait_for", "timeout", 1, 15),
                                       ("asyncio.timeout", "delay", 0, 20)):
        for wait in source.callers(name):
            seconds = argument(wait, param, position)
            if wait not in checked_timeouts and not timeout_is_literal(source, seconds, source.scope(wait), cap):
                source.report(4, wait, f"超时必须取 (0, {cap}] 秒内的模块级数字字面量")
    check_lookup(source, "_find_orca", "orca")
    check_lookup(source, "_find_open", "open")
    seen_orca = set()
    for call in source.callers("_run"):
        seconds = argument(call, "timeout", 1)
        if not timeout_is_literal(source, seconds, source.scope(call), 15):
            source.report(4, call, "每个子进程的超时须取 (0, 15] 秒内的模块级数字字面量")
        argv = command_list(source, call)
        if argv is None or any(isinstance(item, ast.Starred) for item in argv):
            source.report(1, call, "_run() 须接收可核对的参数列表")
            continue
        program = lookup_program(source, argv[0], source.scope(call))
        args = tuple(literal(item) for item in argv[1:])
        if program == "orca":
            # Only terminal create can add --focus, after all required arguments.
            shape = args[:-1] if args[-1:] == ("--focus",) and args[:2] == ("terminal", "create") else args
            if shape not in ORCA_COMMANDS:
                source.report(6, call, f"Orca 子命令或参数形状超出登记范围：{args!r}")
            else:
                seen_orca.add(shape)
        elif program == "open":
            if args not in {("-a", "Terminal", None), ("-a", "Terminal", "-g", None)}:
                source.report(1, call, "open 只许打开生成的 Terminal 脚本，可选 -g")
        else:
            source.report(1, call, "子进程程序只许来自 _find_open() 或 _find_orca()")
    if seen_orca != ORCA_COMMANDS:
        source.report(6, source.tree, "Orca 子命令须恰为 status、repo list 和 terminal create")


def host_arguments(source: Source) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    builders = [node for node in source.tree.body if isinstance(node, FUNCTION)
                and node.name in {"_host_args", "host_arguments"}]
    return builders[0] if len(builders) == 1 else None


def check_host_args(source: Source) -> None:
    builder = host_arguments(source)
    if builder is None:
        source.report(2, source.tree, "缺唯一宿主参数构造函数")
        return
    items = []
    for node in ast.walk(builder):
        if isinstance(node, (ast.List, ast.Tuple)):
            items.extend(node.elts)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "append":
            items.extend(node.args)
    literal_args = {item.value for item in items if isinstance(item, ast.Constant) and isinstance(item.value, str)}
    flags = {node.value for node in ast.walk(builder) if isinstance(node, ast.Constant)
             and isinstance(node.value, str) and node.value.startswith("-") and node.value != "-"}
    transport_words = set().union(*map(set, HOST_TRANSPORT_SHAPES))
    shapes = set()
    for item in items:
        if not isinstance(item, ast.Constant) or item.value not in transport_words:
            continue
        parent = source.parents[item]
        shape = tuple(map(literal, parent.elts)) if isinstance(parent, (ast.List, ast.Tuple)) else ()
        if shape not in HOST_TRANSPORT_SHAPES:
            source.report(2, item, "Codex 专用传输只允许登记的参数组合")
        shapes.add(shape)
    if (flags != HOST_FLAGS | {"--help"} or literal_args - (HOST_FLAGS | transport_words)
            or shapes != HOST_TRANSPORT_SHAPES):
        source.report(2, builder, f"宿主参数超出登记范围，实际字面量 {sorted(flags | literal_args)!r}")


def path_join(node: ast.expr | None) -> tuple[ast.expr, ast.expr] | None:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return node.left, node.right
    return None


def is_call(source: Source, node: ast.expr | None, target: str) -> bool:
    return isinstance(node, ast.Call) and source.name(node.func) == target


def launch_path(source: Source, node: ast.expr | None, scope: ast.AST) -> bool:
    """Recognize launch_root() and paths under it in the startup file module."""
    node = source.value(node, scope)
    if is_call(source, node, "launch_root"):
        return True
    parts = path_join(node)
    if parts is None:
        if not isinstance(node, ast.Name):
            return False
        for loop in source.nodes:
            if (isinstance(loop, ast.For) and source.scope(loop) is scope
                    and isinstance(loop.target, ast.Name) and loop.target.id == node.id
                    and isinstance(loop.iter, ast.Call) and isinstance(loop.iter.func, ast.Attribute)
                    and loop.iter.func.attr == "iterdir" and is_call(source, loop.iter.func.value, "launch_root")):
                return True
        return False
    base, child = parts
    value = literal(child)
    if isinstance(value, str) and (value in {"", ".", ".."} or "/" in value or "\\" in value):
        return False
    for writer, filename in (("write_script", "terminal.command"), ("write_orca_script", "orca.command")):
        if (scope is source.function(writer) and isinstance(base, ast.Name)
                and base.id in {param.arg for param in scope.args.args} and value == filename):
            return True
    return launch_path(source, base, scope)


def write_target(source: Source, call: ast.Call) -> ast.expr | None:
    """Identify path-based writes, including file and directory creation."""
    name = source.name(call.func)
    if name in {"os.open", "os.mkdir", "os.makedirs", "os.chmod", "os.remove", "os.unlink",
                "os.rmdir", "shutil.rmtree", "_write"}:
        return argument(call, "path", 0)
    if name in {"os.rename", "os.replace", "shutil.move", "shutil.copy", "shutil.copy2", "shutil.copyfile"}:
        return argument(call, "dst", 1)
    if not isinstance(call.func, ast.Attribute):
        return None
    if call.func.attr in {"mkdir", "write_text", "write_bytes", "touch", "chmod", "unlink", "rmdir", "symlink_to"}:
        return call.func.value
    if call.func.attr == "open" and name != "os.fdopen":
        modes = [argument(call, "mode", offset) for offset in (0, 1)]
        if any(isinstance(mode, str) and any(char in mode for char in "wax+")
               for mode in map(literal, modes)):
            return call.func.value
    return None


def check_writes(source: Source) -> None:
    writer = source.function("_write")
    for call in source.calls:
        name = source.name(call.func)
        target = write_target(source, call)
        if target is None and name not in {"open", "os.fdopen"}:
            continue
        if source.path != FILES:
            if desktop.permitted_read(source, call):
                continue
            source.report(5, call, "启动文件只许在 files.py 中写入")
            continue
        scope = source.scope(call)
        if scope is writer and name == "os.fdopen":
            continue
        if scope is writer and name == "os.open":
            params = writer.args.posonlyargs + writer.args.args
            if params and source.name(target) == params[0].arg:
                continue
        if target is None or not launch_path(source, target, scope):
            source.report(5, call, "文件操作目标须在 launch_root() 下")
    if source.path == FILES:
        root = source.function("launch_root")
        values = source.returns(root) if root is not None else []
        parts = path_join(values[0]) if len(values) == 1 else None
        if not parts or not is_call(source, parts[0], "aiteam.paths.os_data_dir") or literal(parts[1]) != "launches":
            source.report(5, root or source.tree, "launch_root() 须固定为 os_data_dir() / 'launches'")


def concatenated_parts(value: ast.expr) -> list[ast.expr]:
    if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Add):
        return [*concatenated_parts(value.left), *concatenated_parts(value.right)]
    return [value]


def check_first_message(source: Source) -> None:
    builder = source.function("first_message")
    returns = source.returns(builder) if builder is not None else []
    if len(returns) != 1:
        source.report(7, builder or source.tree, "第一句话须由唯一的 first_message() 拼装")
        return
    output = source.value(returns[0], builder)
    if isinstance(output, ast.JoinedStr):
        pieces = [item.value if isinstance(item, ast.FormattedValue) else item for item in output.values]
    else:
        pieces = concatenated_parts(output)
    header = source.value(pieces[0], builder) if len(pieces) == 3 else None
    if (len(pieces) != 3 or literal(pieces[1]) != "\n"
            or not is_call(source, header, MODULE + ".sources.source_line")
            or not isinstance(pieces[2], ast.Attribute) or pieces[2].attr != "prompt"):
        source.report(7, returns[0], "第一句话的内容须为来源说明、换行、正文，顺序固定")
    elif any(isinstance(node, ast.Attribute) and node.attr == "prompt" for node in ast.walk(header)):
        source.report(7, header, "正文不得进入来源说明")
    writes = []
    for call in source.callers("_write"):
        parts = path_join(source.value(argument(call, "path", 0), source.scope(call)))
        if parts and literal(parts[1]) == "prompt.txt":
            writes.append(call)
    if len(writes) != 1 or not is_call(source, argument(writes[0], "content", 1), "first_message"):
        source.report(7, source.tree, "prompt.txt 须只由 first_message() 的返回值写成")


def check_source_line(source: Source) -> None:
    line = source.function("source_line")
    permitted = {"source", "source_name", "launch_id", "task_id", "language"}
    if line is not None:
        args = line.args
        names = {param.arg for param in args.posonlyargs + args.args + args.kwonlyargs}
        if names and names <= permitted and args.vararg is None and args.kwarg is None:
            return
    source.report(7, line or source.tree, "source_line() 的形参只许来源、拉起号、任务和语言")


def permits_launch_access(path: str, name: str) -> bool:
    return (path == ROUTE or name.removeprefix(MODULE + ".") in MAINTENANCE.get(path, ())
            or (path in desktop.ENTRY_SCOPES and name == desktop.RUN_SESSION))


def launch_imports(source: Source) -> list[tuple[ast.AST, str]]:
    imports = []
    for node in source.nodes:
        if isinstance(node, ast.Import):
            imports.extend((node, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.extend((node, name) for name in imported_names(source.path, node).values())
    return imports


def entry_check(source: Source, imports: list[tuple[ast.AST, str]]) -> None:
    for node, name in imports:
        if in_launch_package(name) and not permits_launch_access(source.path, name):
            source.report(3, node, f"此处无拉起包导入登记：{name}")

    count = 0
    for node, parent in source.parents.items():
        name = source.name(node)
        if (isinstance(node, ast.Attribute) and in_launch_package(name)
                and not permits_launch_access(source.path, name)):
            source.report(3, node, f"此处无拉起包访问登记：{name}")
        if name != ENTRY:
            continue
        if isinstance(parent, ast.Call) and parent.func is node:
            count += 1
        else:
            source.report(3, node, "launch 只许由拉起路由直接调用")
    if source.path == ROUTE and count != 1:
        source.report(3, source.tree, f"路由须恰好调用一次 launch()，现有 {count} 处")


def check_mcp(path: str, tree: ast.Module, problems: list[str]) -> None:
    if not path.startswith("src/aiteam/mcp/"):
        return
    for node in ast.walk(tree):
        value = literal(node)
        if isinstance(value, str) and "settings/session-launch" in value:
            problems.append(f"{path}:{node.lineno} [8] MCP 工具不得访问拉起开关")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    root = parser.parse_args().root.resolve()
    problems: list[str] = []
    required = {WINDOWS: 1, HOST_SCRIPT: 2, ROUTE: 3, ENTRY_FILE: 3, FILES: 5, SOURCES: 7}
    parsed = 0
    seen = set()
    for path in python_files(root):
        full = root / path
        resolved = full.resolve()
        if not resolved.is_relative_to(root):
            problems.append(f"{path}: Python 文件超出当前工作树")
            continue
        if ".worktrees" in resolved.relative_to(root).parts:
            continue
        try:
            tree = ast.parse(full.read_bytes(), filename=str(path))
        except FileNotFoundError:
            continue
        except (OSError, SyntaxError, UnicodeError) as exc:
            problems.append(f"{path}: 无法解析（{exc}）")
            continue
        parsed += 1
        key = path.as_posix()
        required.pop(key, None)
        seen.add(key)
        source = Source(key, tree, problems)
        imports = launch_imports(source)
        desktop.check_access(source, imports)
        if not key.startswith(PACKAGE):
            entry_check(source, imports)
            check_mcp(key, tree, problems)
            continue
        check_package(source)
        check_writes(source)
        desktop_check = desktop.CHECKS.get(key)
        if desktop_check is not None:
            desktop_check(source)
        if key == WINDOWS:
            check_window_calls(source)
        elif key == HOST_SCRIPT:
            check_host_args(source)
        elif key == FILES:
            check_first_message(source)
        elif key == SOURCES:
            check_source_line(source)
        elif key == ENTRY_FILE and not isinstance(source.function("launch"), ast.AsyncFunctionDef):
            source.report(3, source.tree, "拉起包入口须恰有一个 async launch() 定义")
    if seen & desktop.TERMINAL_REQUIRED:
        required.update({path: 3 for path in desktop.TERMINAL_REQUIRED | {desktop.SERVICE} if path not in seen})
    problems.extend(f"{path} [{rule}] 文件缺失，无法核对拉起构造" for path, rule in sorted(required.items()))
    if problems:
        print("\n".join(problems))
        return 1
    print(f"{parsed} 个 Python 文件通过拉起构造检查（8 项）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""I41 construction checks for the fixed desktop session entry and terminal adapters."""

from __future__ import annotations

import ast
import re
from collections import Counter
from functools import cache
from textwrap import dedent
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from check_session_launch import Source

PACKAGE = "src/aiteam/api/session_launch/"
DISPATCH = PACKAGE + "system_terminal.py"
LINUX = PACKAGE + "system_terminal_linux.py"
WINDOWS = PACKAGE + "system_terminal_windows.py"
HOST_EXEC = PACKAGE + "_open_session_host.py"
OPEN_SESSION = PACKAGE + "open_session.py"
DESKTOP_TERMINAL = PACKAGE + "desktop_terminal.py"
SERVICE = PACKAGE + "service.py"
SETTINGS = PACKAGE + "settings.py"
MAC_WINDOWS = PACKAGE + "windows.py"
ROUTE = "src/aiteam/api/routes/session_launch.py"
DESKTOP_HOST = "src/aiteam/desktop/host.py"
CLI = "src/aiteam/cli/commands/launch_cmd.py"

PACKAGE_MODULE = "aiteam.api.session_launch."
RUN_SESSION = PACKAGE_MODULE + "open_session.run_session"
PROCESS_BINDINGS = {
    LINUX: {"subprocess.run"},
    WINDOWS: {"_winapi.CreateProcess", "subprocess.list2cmdline"},
    HOST_EXEC: {"subprocess.run"},
}
PLATFORM_FLAGS = {
    LINUX: {
        "--unit=aiteam-terminal-",
        "-i", "-e", "--window", "--separate", "--execute", "--new-window", "--user",
        "--json=short", "--print-id", "--collect", "--service-type=exec",
    },
    WINDOWS: {"-w"},
}
LINUX_TERMINALS = (
    ("xdg-terminal-exec", ("--",)),
    ("x-terminal-emulator", ("-e",)),
    ("gnome-terminal", ("--window", "--")),
    ("konsole", ("--separate", "-e")),
    ("xfce4-terminal", ("--window", "--execute")),
    ("ptyxis", ("--new-window", "--")),
    ("xterm", ("-e",)),
)
DISPLAY_ENV = {
    "DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS", "HOME", "LANG", "LANGUAGE", "PATH",
    "XDG_CACHE_HOME", "XDG_CONFIG_DIRS", "XDG_CONFIG_HOME", "XDG_CURRENT_DESKTOP",
    "XDG_DATA_DIRS", "XDG_DATA_HOME",
}
DEADLINE = "remaining = deadline - time.monotonic()"
OPEN_SESSION_TOKEN = re.compile(r"(?<![\w-])open-session(?![\w-])")


@cache
def pattern_shape(pattern: str) -> str:
    expected = ast.parse(dedent(pattern).strip()).body[0]
    return ast.dump(expected.value if isinstance(expected, ast.Expr) else expected)


def shape(node: ast.AST | None, pattern: str) -> bool:
    """Compare a source construction with one explicit shape, ignoring line and formatting."""
    return node is not None and ast.dump(node) == pattern_shape(pattern)


def require(source: Source, scope: ast.AST | None, rule: int, description: str, *patterns: str) -> None:
    if scope is not None:
        counts = Counter(ast.dump(node) for node in ast.walk(scope) if source.scope(node) is scope)
        if all(counts[pattern_shape(pattern)] == 1 for pattern in patterns):
            return
    source.report(rule, scope or source.tree, description)


def method(source: Source, owner: str, name: str) -> ast.FunctionDef | None:
    matches = [node for node in source.tree.body if isinstance(node, ast.ClassDef) and node.name == owner]
    methods = [node for cls in matches for node in cls.body if isinstance(node, ast.FunctionDef) and node.name == name]
    return methods[0] if len(methods) == 1 else None


def binding(source: Source, scope: ast.AST | None, name: str, pattern: str) -> bool:
    return scope is not None and shape(source.binding(name, scope), pattern)


def check_bindings(
    source: Source, scope: ast.AST | None, *, parameters: tuple[str, ...] = (), locals_: tuple[str, ...] = (),
) -> None:
    if scope is None:
        return
    assignments = Counter(
        node.id for node in ast.walk(scope) if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del))
        and source.scope(node) is scope
    )
    if any(assignments[name] for name in parameters) or any(assignments[name] != 1 for name in locals_):
        source.report(1, scope, "固定参数或该次开窗的参数构造不得重新赋值")


def repeated(source: Source, node: ast.AST) -> bool:
    scope = source.scope(node)
    while (node := source.parents.get(node)) is not None and node is not scope:
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While, ast.comprehension)):
            return True
    return False


def process_call(source: Source, scopes: list[tuple[ast.AST | None, int, str]]) -> None:
    process_names = PROCESS_BINDINGS[source.path] - {"subprocess.list2cmdline"}
    calls = [call for call in source.calls if source.name(call.func) in process_names]
    if len(calls) != len(scopes):
        source.report(1, source.tree, "适配器只许使用已登记的进程调用点和次数")
    for call in calls:
        if repeated(source, call):
            source.report(4, call, "适配器不得循环执行进程调用")
        if any(keyword.arg in {None, "shell", "executable"} for keyword in call.keywords):
            source.report(1, call, "适配器不得指定 shell、替换程序或透传进程选项")
    for scope, rule, pattern in scopes:
        require(source, scope, rule, "子进程的程序、参数和选项须符合已登记构造", pattern)


def direct_callers(source: Source, name: str) -> list[ast.Call]:
    calls = []
    for node in source.nodes:
        if source.name(node) != name:
            continue
        parent = source.parents.get(node)
        if isinstance(parent, ast.Call) and parent.func is node:
            calls.append(parent)
        else:
            source.report(3, node, f"拉起能力必须直接调用：{name.rsplit('.', 1)[-1]}")
    return calls


def check_one_caller(source: Source, scope: ast.AST | None, name: str, rule: int = 3) -> None:
    calls = direct_callers(source, name)
    if len(calls) != 1 or source.scope(calls[0]) is not scope or repeated(source, calls[0]):
        source.report(rule, scope or source.tree, f"{name.rsplit('.', 1)[-1]} 必须在登记的入口执行一次")


def check_process_references(source: Source) -> None:
    """Keep the narrow subprocess allowance at the named call sites."""
    allowed = PROCESS_BINDINGS.get(source.path, set())
    for node in source.nodes:
        name = source.name(node)
        parent = source.parents.get(node)
        if name in {"subprocess", "_winapi"} and not isinstance(parent, ast.Attribute):
            source.report(1, node, "进程模块不得作为值传递")
        if isinstance(node, ast.Attribute) and node.attr.startswith(
            ("CreateProcess", "ShellExecute", "WinExec"),
        ) and name != "_winapi.CreateProcess":
            source.report(1, node, "不能通过未经登记的原生进程 API 开窗")
        if not name.startswith(("subprocess.", "_winapi.")):
            continue
        if name in {"subprocess.PIPE", "subprocess.DEVNULL", "subprocess.TimeoutExpired"}:
            continue
        if source.path == WINDOWS and name in {"subprocess.STARTUPINFO", "_winapi.CloseHandle"}:
            continue
        if name not in allowed or not isinstance(parent, ast.Call) or parent.func is not node:
            source.report(1, node, f"未登记的进程能力或间接调用：{name}")


def check_dispatch(source: Source) -> None:
    dispatch = source.function("dispatch")
    prepare = source.function("_prepare")
    start = 'asyncio.to_thread(plan.start, (str(entry), "open-session", launch_id), deadline)'
    check_bindings(source, dispatch, parameters=("entry", "launch_id", "deadline"), locals_=("plan", "remaining"))
    adapter = source.function("_adapter")
    require(source, adapter, 1, "只可按当前操作系统选择登记的平台适配器",
            'if sys.platform == "win32":\n    return system_terminal_windows',
            'if sys.platform == "linux":\n    return system_terminal_linux')
    if adapter is not None and len(source.returns(adapter)) != 3:
        source.report(1, adapter, "终端适配器只支持 Windows 和 Linux")
    require(source, dispatch, 1, "终端只能接收绝对程序路径、open-session 和完整编号",
            'if not entry.is_absolute() or "\\0" in str(entry) or not math.isfinite(deadline):\n'
            '    return "unavailable"',
            'if str(UUID(launch_id)) != launch_id:\n    return "unavailable"',
            "plan = await _prepare(deadline)", DEADLINE,
            'if plan is None or remaining <= 0:\n    return "unavailable"',
            f"async with asyncio.timeout(remaining):\n    return await {start}")
    require(source, prepare, 4, "终端探测须受同一个截止时间约束", DEADLINE,
            "adapter = _adapter()",
            "async with asyncio.timeout(remaining):\n    return await asyncio.to_thread(adapter.prepare, deadline)")
    for node in source.nodes:
        if source.name(node) == "plan.start":
            parent = source.parents[node]
            if not shape(parent, start) or source.scope(node) is not dispatch or repeated(source, node):
                source.report(1, node, "终端启动只能由 dispatch 直接执行一次")


def check_windows(source: Source) -> None:
    start = method(source, "Terminal", "start")
    prepare = source.function("prepare")
    check_bindings(source, start, parameters=("entry", "deadline"), locals_=("env", "candidates", "command", "flags"))
    require(source, start, 1, "Windows 只许启动 wt 新窗或固定入口的新控制台",
            'if PureWindowsPath(entry[0]).suffix.lower() != ".exe" or \'"\' in entry[0]:\n'
            '    return "unavailable"',
            'if self.wt is not None:\n'
            '    candidates.insert(0, ((str(self.wt), "-w", "new", "new-tab", *entry), 0))')
    if not binding(source, start, "candidates", "[(entry, _CREATE_NEW_CONSOLE)]") or not binding(
        source, source.tree, "_CREATE_NEW_CONSOLE", "0x00000010",
    ):
        source.report(1, start or source.tree, "Windows 默认控制台只使用固定入口和 CREATE_NEW_CONSOLE")
    require(source, start, 4, "Windows 创建结果不明时不得继续尝试开窗", """
        for command, flags in candidates:
            if time.monotonic() >= deadline:
                return "unavailable"
            try:
                _create_process(command, flags, env)
            except OSError as error:
                if getattr(error, "winerror", None) not in _NOT_CREATED:
                    return "unknown"
            else:
                return "sent"
        """)
    if not binding(source, source.tree, "_NOT_CREATED", "{2, 3, 5, 193, 740, 1260, 1920}"):
        source.report(4, source.tree, "Windows 仅在确定未创建进程的错误码下才可退回新控制台")
    require(source, start, 1, "新窗口环境只沿用清理后的必要变量",
            "env = scrub_session_env()", """
            for key in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "CLAUDE_PLUGIN_ROOT"):
                env.pop(key, None)
            """)
    require(source, prepare, 1, "Windows 只有在交互桌面可用时才能选中终端",
            'if time.monotonic() >= deadline or not _has_desktop():\n    return None',
            "return Terminal(_find_wt())")
    require(source, source.function("_find_wt"), 1, "Windows Terminal 只能查找 wt.exe",
            'candidate = directory / "wt.exe"')
    desktop = source.function("_has_desktop")
    require(source, desktop, 1, "Windows 开窗必须验证进程、用户会话和交互桌面",
            'kernel = ctypes.WinDLL("kernel32", use_last_error=True)',
            "return _outside_job(kernel) and _active_session(kernel) and _on_input_desktop(kernel)")
    if desktop is not None and len(source.returns(desktop)) != 2:
        source.report(1, desktop, "Windows 交互桌面探测只能返回检查结果或失败")
    create = source.function("_create_process")
    check_bindings(source, create, parameters=("argv", "flags", "env"))
    process_call(source, [(create, 1, """
        CreateProcess(argv[0], subprocess.list2cmdline(argv), None, None, False, flags, env, None,
                      subprocess.STARTUPINFO())
        """)])
    for node in source.nodes:
        if source.scope(node) is start and isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            parent = source.parents[node]
            if node.id == "candidates" and not (
                shape(source.parents.get(parent),
                      'candidates.insert(0, ((str(self.wt), "-w", "new", "new-tab", *entry), 0))')
                or isinstance(parent, ast.For) and parent.iter is node
            ):
                source.report(1, node, "Windows 候选只许按已登记顺序构造和遍历")
    for name in ("_create_process", "subprocess.list2cmdline", "subprocess.STARTUPINFO"):
        if len(source.callers(name)) != 1:
            source.report(1, source.tree, f"Windows 进程参数构造须恰有一处：{name}")


def check_linux(source: Source) -> None:
    start = method(source, "Terminal", "start")
    query = source.function("_query")
    check_bindings(source, start, parameters=("entry", "deadline"),
                   locals_=("assignments", "command_args", "literal_args", "argv", "remaining"))
    check_bindings(source, query, parameters=("argv", "env", "deadline"), locals_=("remaining",))
    if not binding(source, source.tree, "_TERMINALS", repr(LINUX_TERMINALS)):
        source.report(1, source.tree, "Linux 终端名单、顺序及每种终端的选项必须符合登记")
    desktop_keys = source.binding("_DESKTOP_KEYS", source.tree)
    if not isinstance(desktop_keys, ast.Call) or source.name(desktop_keys.func) != "frozenset" or (
        len(desktop_keys.args) != 1 or desktop_keys.keywords or not isinstance(desktop_keys.args[0], ast.Set)
        or {node.value for node in desktop_keys.args[0].elts if isinstance(node, ast.Constant)} != DISPLAY_ENV
        or len(desktop_keys.args[0].elts) != len(DISPLAY_ENV)
    ):
        source.report(1, source.tree, "Linux 终端环境须来自登记的变量白名单")
    if not binding(source, source.tree, "_MANAGER_QUERY", repr((
        "--user", "--json=short", "get-property", "org.freedesktop.systemd1",
        "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager", "Environment",
    ))):
        source.report(1, source.tree, "只许向用户级管理器读取环境")
    require(source, start, 1, "Linux 只许用一次性管理器单元按分列参数打开所选终端",
            'assignments = (f"{key}={value}" for key, value in self.environment.items())',
            'command_args = ("-i", "--", *assignments, *self.terminal_argv, *entry)',
            'literal_args = (arg.replace("$", "$$") for arg in command_args)',
            'argv = (self.runner, "--user", "--collect", "--service-type=exec", '
            'f"--unit=aiteam-terminal-{entry[-1]}", "--", self.env_program, *literal_args)')
    require(source, start, 4, "Linux 发出创建请求前必须检查剩余时间", DEADLINE,
            'if remaining <= 0:\n    return "unavailable"')
    require(source, query, 4, "只读探测须服从剩余时间", DEADLINE, 'if remaining <= 0:\n    return None')
    process_call(source, [(start, 1, """
        subprocess.run(argv, env=self.manager_transport, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=remaining, check=False)
        """), (query, 1, """
        subprocess.run(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.DEVNULL, timeout=min(remaining, 3), check=False)
        """)])
    check_linux_selection(source)


def check_linux_selection(source: Source) -> None:
    prepare = source.function("prepare")
    require(source, prepare, 1, "Linux 只许启动登记终端，且图形环境不可用时不应开窗",
            'busctl = _which("busctl", api_env["PATH"])',
            'runner = _which("systemd-run", api_env["PATH"])',
            'env_program = _which("env", api_env["PATH"])', """
            env = _graphical_environment(manager, api_env, path, deadline)
            """, """
            if env is None:
                env = _graphical_environment(api_env, manager, path, deadline)
            """, "if env is None:\n    return None", """
            for name, arguments in _TERMINALS:
                if name == "xterm" and "DISPLAY" not in env:
                    continue
                program = _which(name, path)
                if not program or (name == "xdg-terminal-exec" and not _xdg_has_default(program, env, deadline)):
                    continue
                return Terminal(runner, env_program, (program, *arguments), api_env, env)
            """)
    require(source, source.function("_desktop_environment"), 1, "终端环境须按图形会话变量筛选",
            'env = {key: value for key, value in source if key in _DESKTOP_KEYS or key.startswith("LC_")}')
    require(source, source.function("_graphical_environment"), 1, "Linux 必须探测至少一种可用图形环境",
            "x11 = _x11_available(env, deadline)", "wayland = _wayland_available(env, deadline)",
            "if not (x11 or wayland):\n    return None")
    require(source, source.function("_which"), 1, "Linux 终端程序须来自限定搜索路径",
            "path = shutil.which(name, path=search)", "return path if path and os.path.isabs(path) else None")
    require(source, source.function("_x11_available"), 1, "X11 探测须验证本地显示，且只许查询 xdpyinfo",
            'match = _LOCAL_X_DISPLAY.fullmatch(env.get("DISPLAY", ""))',
            "if match is None:\n    return False",
            'xdpyinfo = _which("xdpyinfo", env["PATH"])',
            'return xdpyinfo is not None and _query((xdpyinfo,), env, deadline) is not None')
    require(source, source.function("_wayland_available"), 1, "Wayland 须核对显示位置并经只读工具确认连接",
            "if not _wayland_location(env):\n    return False",
            'wayland_info = _which("wayland-info", env["PATH"])',
            'return wayland_info is not None and _query((wayland_info,), env, deadline) is not None')
    require(source, source.function("_wayland_location"), 1, "相对 Wayland 显示名须使用本用户运行目录",
            'runtime = Path(env.get("XDG_RUNTIME_DIR", ""))',
            'if not runtime.is_absolute() or path.name != name or name in {".", ".."}:\n    return False',
            "return stat.S_ISDIR(folder.st_mode) and folder.st_uid == os.getuid() "
            "and stat.S_IMODE(folder.st_mode) == 0o700")
    require(source, source.function("_xdg_has_default"), 1, "xdg 只许用明确支持的只读选项查默认终端",
            'if not script.startswith(b"#!") or not _XDG_PRINT_ID.search(script):\n    return False')
    allowed_queries = {
        "_manager_environment": "_query((busctl, *_MANAGER_QUERY), env, deadline)",
        "_x11_available": "_query((xdpyinfo,), env, deadline)",
        "_wayland_available": "_query((wayland_info,), env, deadline)",
        "_xdg_has_default": '_query((program, "--print-id"), {**env, "XDG_CACHE_HOME": cache}, deadline)',
    }
    for scope, query in allowed_queries.items():
        require(source, source.function(scope), 1, "图形环境探测只许发送登记的只读命令", query)
    if len(direct_callers(source, "_query")) != len(allowed_queries):
        source.report(1, source.tree, "只读探测调用次数超出登记")


def check_host(source: Source) -> None:
    execute = source.function("execute_host")
    check_bindings(source, execute, parameters=("program", "row", "prompt"), locals_=("env", "mode"))
    require(source, execute, 2, "宿主通过统一宿主参数构造器接收单个正文参数",
            "mode = 'legacy' if row.host == 'codex' and _supports_no_daemon(program, row.cwd, env) else 'tui'")
    require(source, execute, 1, "终端中的宿主进程须清除原会话身份并沿用登记账号",
            "env = scrub_session_env()", """
            for key in ("AITEAM_LAUNCH_ID", "AITEAM_BUILD_ID", "AITEAM_DESKTOP_VERSION_DIR",
                        "AITEAM_DESKTOP_ROOT", "AITEAM_RUNTIME_MANAGER"):
                env.pop(key, None)
            """, "env.update(host_environment(row))")
    probe = source.function("_supports_no_daemon")
    check_bindings(source, probe, parameters=("program", "cwd", "env"))
    process_call(source, [(probe, 1, """
        subprocess.run([program, "--help"], cwd=cwd, env=env, timeout=10, check=False,
                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        """), (execute, 2, """
        subprocess.run([program, *host_arguments(row, mode), prompt],
                       cwd=row.cwd, env=env, check=False)
        """)])
    require(source, source.function("find_host"), 1, "Windows 只能通过原生宿主查找器启动登记的程序",
            'name = "codex" if row.host == "codex" else "claude"',
            "if _WINDOWS:\n    return _windows_host(row, name)")
    native = source.function("_windows_host")
    require(source, native, 1, "Windows 宿主只许使用原生程序",
            'if configured.suffix.lower() != ".exe":\n    raise UnsupportedHostWrapperError',
            'configured = executables.configured(executables.CODEX_ENV)',
            'standalone = _codex_home(row) / executables.CODEX_STANDALONE_BIN / f"{name}.exe"')
    returns = source.returns(native) if native is not None else []
    expected = Counter(pattern_shape(item) for item in ("candidate", "candidate", "configured", "standalone", "None"))
    if Counter(map(ast.dump, returns)) != expected:
        source.report(1, native or source.tree, "Windows 宿主只能从原生程序查找结果返回")
    if native is not None:
        paths = [node.value for node in ast.walk(native) if isinstance(node, ast.Assign)
                 and any(isinstance(target, ast.Name) and target.id == "candidate" for target in node.targets)]
        if len(paths) != 2 or not all(shape(path, 'directory / f"{name}.exe"') for path in paths):
            source.report(1, native, "Windows 候选宿主必须使用对应的 .exe")


def permitted_environment(source: Source, node: ast.AST) -> bool:
    parent = source.parents[node]
    caller = source.parents.get(parent)
    scope = source.scope(node)
    if source.path == LINUX and scope is source.function("prepare"):
        return shape(source.parents.get(caller), "_desktop_environment(os.environ.items())")
    return False


CHECKS = {
    DISPATCH: check_dispatch, LINUX: check_linux, WINDOWS: check_windows, HOST_EXEC: check_host,
}


def permitted_read(source: Source, call: ast.Call) -> bool:
    return (source.path == LINUX and source.scope(call) is source.function("_xdg_has_default")
            and shape(call, 'open(program, "rb")'))


def permitted_sleep(source: Source, node: ast.AST) -> bool:
    return (source.path == DESKTOP_TERMINAL and source.scope(node) is source.function("_await_terminal")
            and shape(source.parents.get(node), "asyncio.sleep(0.1)"))


def check_desktop_terminal(source: Source) -> None:
    window = source.function("open_window")
    await_terminal = source.function("_await_terminal")
    check_bindings(source, window, parameters=("root", "row", "store", "focus"), locals_=("entry", "deadline"))
    if not binding(source, source.tree, "_OPEN_SECONDS", "20"):
        source.report(4, source.tree, "桌面拉起共用二十秒截止时间")
    require(source, window, 1, "只有已登记的固定入口和拉起号可交给系统终端",
            'entry = layout.executable(root, "aiteam-host")',
            "deadline = time.monotonic() + _OPEN_SECONDS", """
            async with asyncio.timeout(_OPEN_SECONDS):
                if not await store.note_terminal_attempt(row.id):
                    return _unknown("interrupted")
                result = await system_terminal.dispatch(entry, row.id, focus=focus, deadline=deadline)
                if result == "unavailable":
                    return await asyncio.to_thread(_manual, root, row.id)
                if result != "sent":
                    return _unknown("open_failed")
                return await _await_terminal(store, row.id)
            """)
    require(source, await_terminal, 4, "只许在原请求内有限等待已登记报到",
            "range(200)", "await store.get(launch_id)", "await asyncio.sleep(0.1)")
    check_one_caller(source, window, PACKAGE_MODULE + "system_terminal.dispatch", 4)
    check_one_caller(source, window, "_await_terminal", 4)
    if await_terminal is not None:
        loops = [node for node in ast.walk(await_terminal) if isinstance(node, (ast.For, ast.AsyncFor))]
        sleeps = direct_callers(source, "asyncio.sleep")
        if len(loops) != 1 or not shape(loops[0].iter, "range(200)") or len(sleeps) != 1 or (
            source.parents.get(sleeps[0]) not in [node.value for node in loops[0].body if isinstance(node, ast.Expr)]
        ):
            source.report(4, await_terminal, "终端回执最多等待 200 轮，每轮最多休眠 0.1 秒")


def check_open_session(source: Source) -> None:
    consume = source.function("_consume")
    run_host = source.function("_run_host")
    require(source, consume, 3, "只可消费一次已登记的会话拉起",
            "row = runner.run(store.claim_open(launch_id, manual=manual))",
            "prompt = runner.run(_validated_prompt(row, db_url))", "_run_host(row, prompt)")
    if consume is not None and not any(
        isinstance(node, ast.If) and shape(node.test, "row is None")
        and len(node.body) == 1 and isinstance(node.body[0], ast.Return) for node in consume.body
    ):
        source.report(3, consume, "未能认领时须立即返回")
    require(source, source.function("_validated_prompt"), 7, "固定入口只从已经写好的第一句话文件读取正文",
            "prompt = await files.read_launch_prompt(row)")
    check_bindings(source, run_host, parameters=("row", "prompt"), locals_=("program",))
    require(source, run_host, 2, "只能用登记宿主程序直接接收正文",
            "program = find_host(row)", "return execute_host(program, row, prompt)")
    for suffix in ("execute_host", "find_host"):
        check_one_caller(source, run_host, PACKAGE_MODULE + "_open_session_host." + suffix)
    check_one_caller(source, consume, "_run_host")
    check_one_caller(source, source.function("run_session"), "_consume")


# A module import only authorizes the registered members for that caller.
PROTECTED_ACCESS = {
    "desktop_terminal": {
        SERVICE: {"", ".program", ".open_window"}, MAC_WINDOWS: {"", ".availability"},
        SETTINGS: {"", ".program"},
    },
    "system_terminal": {DESKTOP_TERMINAL: {"", ".available", ".dispatch"}},
    "system_terminal_linux": {DISPATCH: {"", ".prepare", ".Terminal"}},
    "system_terminal_windows": {DISPATCH: {"", ".prepare", ".Terminal"}},
    "open_session": {DESKTOP_HOST: {".run_session"}, CLI: {".run_session"}},
    "_open_session_host": {OPEN_SESSION: {".find_host", ".execute_host", ".UnsupportedHostWrapperError"}},
    "windows": {SERVICE: {"", ".open_window"}, ROUTE: {"", ".availability"}},
    "service": {
        PACKAGE + "__init__.py": {"", ".submit"}, "src/aiteam/api/deps.py": {"", ".drain"},
    },
}
ENTRY_SCOPES = {
    DESKTOP_HOST: ("_open_session", "return run_session(argv[0])"),
    CLI: ("_manual", "raise typer.Exit(run_session(launch_id, manual=True))"),
}
ALLOWED_SESSION_URLS = {ROUTE, CLI, "src/aiteam/mcp/tools/channels.py"}
TERMINAL_PROGRAMS = {
    WINDOWS: {"wt.exe", "conhost.exe"},
    LINUX: {"systemd-run", *(program for program, _ in LINUX_TERMINALS)},
}
COMMAND_HELPERS = {
    "aiteam.desktop.host._open_session",
    "aiteam.cli.commands.launch_cmd._manual",
    "aiteam.cli.commands.launch_cmd._post_launch",
}



def allows_access(path: str, name: str) -> bool:
    if name in COMMAND_HELPERS:
        return False
    if not name.startswith(PACKAGE_MODULE):
        return True
    module, sep, member = name.removeprefix(PACKAGE_MODULE).partition(".")
    if module == "*":
        return False
    if module not in PROTECTED_ACCESS:
        return True
    return sep + member in PROTECTED_ACCESS[module].get(path, ())


def check_access(source: Source, imported: list[tuple[ast.AST, str]]) -> None:
    for node, name in imported:
        if not allows_access(source.path, name):
            source.report(3, node, f"此处无桌面拉起能力登记：{name}")
    for node in source.nodes:
        if isinstance(node, ast.Attribute) and not allows_access(source.path, source.name(node)):
            source.report(3, node, f"此处无桌面拉起能力登记：{source.name(node)}")
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            check_entry_literal(source, node)
        if source.name(node) != RUN_SESSION:
            continue
        owner, _ = ENTRY_SCOPES.get(source.path, (None, None))
        parent = source.parents.get(node)
        if owner is None or source.scope(node) is not source.function(owner) or (
            not isinstance(parent, ast.Call) or parent.func is not node
        ):
            source.report(3, node, "固定终端入口只许由显式命令直接调用")
    if source.path in ENTRY_SCOPES:
        owner, call = ENTRY_SCOPES[source.path]
        scope = source.function(owner)
        require(source, scope, 3, "拉起编号必须直接来自显式命令参数", call)
        check_one_caller(source, scope, RUN_SESSION)
        check_command_entry(source)


def _service_handoff(source: Source, node: ast.Constant) -> bool:
    """systemd-run also moves a one-time service controller outside the old API's control group."""
    if source.path != "src/aiteam/runtime/restart_worker.py" or node.value != "systemd-run":
        return False
    worker = source.function("start_control_process")
    if source.scope(node) is not worker or not shape(source.parents.get(node), """
        ["systemd-run", "--user", "--collect", "--service-type=exec", "--quiet",
         *options, "--", *(word.replace("$", "$$") for word in command)]
    """):
        return False
    require(source, worker, 3, "独立进程只许处理本机服务重启和保活切换",
            'target = provider.current()',
            'module = {"restart": "aiteam.runtime.restart_worker", '
            '"resident": "aiteam.desktop.resident_handoff"}[action]',
            'command = [target.python, "-m", module, *parameters]',
            'options = [f"--setenv={key}={env[key]}" for key in names if env.get(key)]')
    return True


def check_entry_literal(source: Source, node: ast.Constant) -> None:
    if not source.path.startswith(("src/", "plugin/", "desktop/")) or source.path.startswith("desktop/probes/"):
        return
    if OPEN_SESSION_TOKEN.search(node.value) and source.path not in {DISPATCH, DESKTOP_HOST}:
        source.report(3, node, "固定终端命令只许出现在显式终端分发和固定入口")
    binary = node.value.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for path, names in TERMINAL_PROGRAMS.items():
        if binary in names and source.path != path and not _service_handoff(source, node):
            source.report(3, node, "系统终端程序只能由登记的平台适配器查找或启动")
    if "/session-launches" in node.value and source.path not in ALLOWED_SESSION_URLS:
        source.report(3, node, "开窗 REST 地址只许出现在显式拉起入口")
    parent = source.parents.get(node)
    if isinstance(parent, ast.Call) and source.name(parent.func) in {"importlib.import_module", "__import__"}:
        if not allows_access(source.path, node.value):
            source.report(3, node, "不得以动态导入取得开窗能力")


def check_command_entry(source: Source) -> None:
    if source.path == DESKTOP_HOST:
        main = source.function("main")
        check_one_caller(source, main, "_open_session")
        require(source, main, 3, "固定入口只接受直接传来的 open-session 子命令",
                'if argv[:1] == ["open-session"]:\n    return _open_session(argv[1:])')
        return
    launch = source.function("launch")
    check_one_caller(source, launch, "_manual")
    for call in source.callers("_manual"):
        if not shape(call, "_manual(manual)"):
            source.report(3, call, "手动拉起编号须取自用户输入")
        node = source.parents.get(call)
        guard = source.parents.get(node)
        if not isinstance(guard, ast.If) or not shape(guard.test, "manual is not None") or node not in guard.body:
            source.report(3, call, "手动拉起须由显式 --manual 参数分支进入")


def check_service(source: Source) -> None:
    window = source.function("_open")
    record = source.function("_record")
    submit = source.function("submit")
    check_one_caller(source, window, PACKAGE_MODULE + "desktop_terminal.open_window")
    check_one_caller(source, window, PACKAGE_MODULE + "windows.open_window")
    check_one_caller(source, record, "_open")
    check_one_caller(source, submit, "_jobs.submit")
    require(source, window, 3, "只有一次性登记的拉起请求可调用系统终端",
            """
            if program := await asyncio.to_thread(desktop_terminal.program):
                return await desktop_terminal.open_window(row, store, program, focus=focus)
            """)
    require(source, submit, 4, "复用原有每请求一次提交，不新增调度任务",
            '_jobs.submit(("launch", row.id), work)')
    records = direct_callers(source, "_record")
    if len(records) != 1 or source.scope(source.scope(records[0])) is not submit or repeated(source, records[0]):
        source.report(4, submit or source.tree, "会话拉起只能在本次 API 请求的作业中登记")
    require(source, record, 3, "先写入原始请求，才能按该记录开窗", "await store.create(row)",
            "await _open(store, row, language, focus)")


CHECKS.update({
    DESKTOP_TERMINAL: check_desktop_terminal, OPEN_SESSION: check_open_session, SERVICE: check_service,
})
TERMINAL_REQUIRED = {DISPATCH, LINUX, WINDOWS, HOST_EXEC, OPEN_SESSION, DESKTOP_TERMINAL, DESKTOP_HOST, CLI}

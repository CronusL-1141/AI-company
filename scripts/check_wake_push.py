#!/usr/bin/env python3
"""I26 - wake push construction gate (syntax-level, tracked and untracked files).

Spec: docs/wake-layer-relocation-design.md, section 8 (the I26 items) and
section 2.3 (batch 0: what the API must not inherit from the session that
starts it). This file holds items 1, 2, 5, 6, 7 and 8; items 3, 4, 9 and 10
land with the transports they guard (the Claude Code and Codex batches).

Item 2 - the API process holds no session credentials.
  The API is a shared, long-lived service, and whichever session happens to
  start it must not hand it that session's inbox credentials or identity. A
  process holding the inbox token can write to that session's socket as the
  session's own child instead of as an outside peer.
  (a) Every call under src/, plugin/, scripts/ and the top-level *.py files
      that starts the API passes env= taken from the scrub function: a direct
      call, or a name every binding of which in that scope is such a call. A
      call "starts the API" when a string naming the API module reaches it
      through literals, local names or a same-file function that returns the
      command. Every such string has to reach a checked launch or be listed in
      NOT_LAUNCHED; an in-process start is listed in IN_PROCESS and has to
      scrub its own environment before the launch. Each entry names the file,
      the enclosing function and the literal, and must match exactly one string.
  (b) The first statement of the API module (after the docstring and
      __future__ imports) imports the process scrub, and the next one calls it.
      Importing the API module therefore scrubs the importing process, so no
      code outside src/aiteam/api/ may import it.
  (c) The scrub list in the scrub module contains the messaging prefix, the
      Claude Code and Codex session id names and the launching-session names
      (REQUIRED_NAMES); the scrub functions exist once and
      use the list; the scrub module imports the standard library only (the Codex
      scripts load it by path, beside whatever aiteam copy is installed).
  (d) Outside the scrub module and this file, no code names the inbox token
      variable (Python string literals, plus the raw text of shell and JS/TS
      files).
  (e) The push code (every file under src/aiteam/api/wake_push/ and the
      ledger store) and session_registry.py hold no literal ending in ".key"
      and no "auth" literal (the frame type that authenticates as the session).
Item 1 - one way in, one way out.
  The push entry (wake_on_message) is called exactly once outside tests, in the
  functions listed in PUSH_ENTRY_CALLERS: today only send_channel_message. The
  LAN peer route adds its own named function there, so the set becomes exactly
  two callers, each called once. The transport call (.deliver) appears exactly
  once, in the entry file. Outside the push package no code names a transport
  object (TRANSPORT, TRANSPORTS) or calls a transport function (.deliver,
  .unreachable), except the files in TRANSPORT_USERS, each with its reason (the
  B0 acceptance script); a listed file that no longer uses one fails. Under src/
  and plugin/, asyncio.open_unix_connection and socket.AF_UNIX appear only in the
  Claude Code transport file (SOCKET_HOME).
Item 5 - the switch is read first. The two switch defaults are module-level
  boolean literals; the first statement of the entry, and of both observer
  recorders (observe, observe_turn), returns at once when nothing is live; the
  function that calls the transport reads the switch again before the call.
Item 6 - no background, no retry, bounded. The push code imports none of
  threading, sched, multiprocessing, subprocess or concurrent, and holds no
  while loop and no asyncio.sleep; each limit in PUSH_CAPS is defined exactly
  once as a module-level number literal within its cap; the transports' time
  limits (TRANSPORT_CAPS: Claude Code 3 s, Codex 20 s) are bounded the same way
  where defined, at most once.
Item 7 - no read watermark. The identity files (IDENTITY_FILES, each of which
  must exist) and the push code never name the read-watermark writer or its
  table: no name, attribute or imported name set_channel_cursor /
  ChannelReadCursorModel, and no string naming either of them, the table
  channel_read_cursors or the read-cursor route. A read watermark is keyed by
  the name a message mentions and moves only by channel_read_ack; which session
  holds that name, and whether it was woken, is not its business.
Item 8 - the tool surface stays shut. Nothing under src/aiteam/mcp/ imports a
  push module or names the switch endpoint (settings/wake-push): an agent cannot
  switch waking on through a tool.

Blind spots (left to review and to the subprocess tests that read a launched
API's initial environment): module paths or variable names assembled at
runtime; once a command reaches one checked launch, its other uses through an
attribute, a container or another module are not followed; and a scrubbed dict
repopulated through method calls (env.update(os.environ)). A command string that
reaches no launch at all fails the check rather than slipping through.

Usage: python3 scripts/check_wake_push.py    (from the repo root)
Exit code: 0 = pass, 1 = violation.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SELF = "scripts/check_wake_push.py"

SCRUB_MODULE = "src/aiteam/session_env.py"
SCRUB_CALL = "scrub_session_env"
SELF_SCRUB_CALL = "scrub_process_env"
NAME_TEST = "is_session_env_name"
PREFIX_LIST = "SESSION_ENV_PREFIXES"
NAME_LIST = "SESSION_ENV_NAMES"
REQUIRED_PREFIXES = frozenset({"CLAUDE_CODE_MESSAGING_"})
REQUIRED_NAMES = frozenset({
    "CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID",
    # The launching sessions and their notes folder (task ac69016d).
    "CLAUDE_CODE_LAUNCHED_BY_SESSION_IDS", "CLAUDE_CODE_CHILD_NOTES_DIR",
})
TOKEN_NAME = "CLAUDE_CODE_MESSAGING_" + "TOKEN"

API_MODULE = "src/aiteam/api/app.py"
API_PACKAGE = "src/aiteam/api/"
API_DOTTED = "aiteam.api.app"

# Callables that start a process (matched on the called name or attribute).
LAUNCHERS = frozenset({
    "Popen", "run", "call", "check_call", "check_output", "getoutput", "getstatusoutput",
    "create_subprocess_exec", "create_subprocess_shell", "run_process", "open_process",
    "spawn", "system", "popen", "posix_spawn", "posix_spawnp",
    "execv", "execve", "execvp", "execvpe", "execl", "execle", "execlp", "execlpe",
    "spawnv", "spawnve", "spawnvp", "spawnvpe", "spawnl", "spawnle", "spawnlp", "spawnlpe",
})
# Each entry covers exactly one string: (path, enclosing function, the literal itself).
# A second string in the same scope, even an identical one, needs its own launch check.
# Strings naming the API module that start nothing -> reason.
NOT_LAUNCHED = {
    ("plugin/hooks/session_bootstrap.py", "_local_api_listening.identity", "aiteam.api.app:create_app"):
        "read-only listener identity match for compact/clear grace; starts no API",
    ("src/aiteam/hooks/session_bootstrap.py", "_local_api_listening.identity", "aiteam.api.app:create_app"):
        "read-only listener identity match for compact/clear grace; starts no API",
    ("src/aiteam/services/external_exec_guard.py", "_is_api_command", "aiteam.api.app:create_app"):
        "process identity match to preserve shared API families; starts no API",
    ("src/aiteam/mcp/_autostart.py", "<module>", "aiteam.api.app:create_app"):
        "process identity match in _is_api_command",
}
# In-process starts: the enclosing function calls scrub_process_env() before the launch.
IN_PROCESS = {
    ("src/aiteam/cli/commands/up_cmd.py", "up", "aiteam.api.app:create_app"),
}

# The wake push code: the package, plus the store of its two tables.
PUSH_PACKAGE = "src/aiteam/api/wake_push/"
PUSH_STORE = "src/aiteam/storage/wake_push.py"
# Files the push code must have (a rename cannot take one out of the items below).
PUSH_ENTRY_FILE = PUSH_PACKAGE + "entry.py"
PUSH_SWITCH_FILE = PUSH_PACKAGE + "switches.py"
PUSH_OBSERVER_FILE = PUSH_PACKAGE + "observer.py"
PUSH_TRANSPORT_FILE = PUSH_PACKAGE + "transport.py"

SOCKET_NAMES = frozenset({"open_unix_connection", "AF_UNIX"})
# The Claude Code transport (batch S4) is the one file allowed a unix socket.
SOCKET_HOME = PUSH_PACKAGE + "claude_code.py"
KEY_FILE_OUTSIDE_PUSH = "src/aiteam/api/session_registry.py"

# Item 1: the entry, and the functions that call it as (file, enclosing function), one
# call in each. The LAN peer delivery (docs/lan-peer-accounts-design.md section
# 3.11.8) adds its own named function here when it lands: two entries, one call each.
PUSH_ENTRY = "wake_on_message"
PUSH_ENTRY_CALLERS = frozenset({("src/aiteam/api/routes/channels.py", "send_channel_message")})
# Transports are called once, in the entry file (.deliver). Outside the push package
# nothing names a transport object or calls a transport function, except the files
# listed in TRANSPORT_USERS (file -> why). An entry whose file exists and no longer
# uses a transport fails, so the list cannot outlive its reason.
TRANSPORT_CALL = "deliver"
TRANSPORT_NAMES = frozenset({"TRANSPORT", "TRANSPORTS"})
TRANSPORT_FUNCTIONS = frozenset({TRANSPORT_CALL, "unreachable"})
TRANSPORT_USERS = {
    "scripts/wake_push_accept.py": "B0 验收按设计经产品传输直接投一次（设计 §11 B0），缺省干跑",
}

# Item 5: the defaults are module-level bool literals in the switch file; these calls
# are the switch tests (switch file functions).
SWITCH_DEFAULTS = ("CC_ENABLED_DEFAULT", "CODEX_ENABLED_DEFAULT")
SWITCH_TESTS = frozenset({"live", "live_for"})
# Observer functions that record something; each begins with a switch test.
OBSERVER_RECORDERS = ("observe", "observe_turn")

# Item 6
PUSH_FORBIDDEN_IMPORTS = frozenset({"threading", "sched", "multiprocessing", "subprocess", "concurrent"})
# Constant -> upper bound. Each is a module-level number literal of the push code,
# defined once, above 0.
PUSH_CAPS = {
    "TAKEOVER_WINDOW_HOURS": 24,  # how long a send keeps the conversation (design: 12)
    "BUDGET_ATTEMPTS": 10,  # attempts at one session per budget window (design: 6)
    "FANOUT_CAP": 4,  # sessions one message pushes to
    "MERGE_MINUTES": 60,  # an unread push holds the next one this long (design: 30)
    "WAIT_FALLBACK_MINUTES": 15,  # a channel_wait in flight without readable arguments (design: 10)
    "WAIT_TIMEOUT_MAX_SECONDS": 7200,  # channel_wait's own timeout_seconds limit
    "WAIT_IO_MAX_SECONDS": 60,  # channel_wait's own io_timeout_seconds limit
}
# The transports' time limits: bounded where defined (at most once, a number literal),
# not required, since each lives in its own transport file.
TRANSPORT_CAPS = {
    "WRITE_BUDGET_S": 3,  # Claude Code: connect plus write (design: 2)
    "QUEUE_TIMEOUT_SECONDS": 20,  # Codex: codex queue (design: 15)
}

# Item 8: the tool surface never reaches the push code or its switch endpoint.
MCP_PACKAGE = "src/aiteam/mcp/"
PUSH_MODULES = ("aiteam.api.wake_push", "aiteam.storage.wake_push")
SWITCH_ROUTE_TEXT = "settings/wake-push"

# Item 7, identity part: the channel identity code, file by file. A missing file fails,
# so renaming one cannot quietly take it out of the check.
IDENTITY_FILES = (
    "src/aiteam/storage/channel_identities.py",
    "src/aiteam/api/channel_identity.py",
    "src/aiteam/api/channel_identity_reads.py",
    "src/aiteam/api/channel_identity_observer.py",
    "src/aiteam/api/session_presence.py",
    "src/aiteam/api/routes/channel_identities.py",
    "src/aiteam/services/notices/identity_note.py",
)
WATERMARK_WRITERS = frozenset({"set_channel_cursor", "ChannelReadCursorModel"})
WATERMARK_TEXTS = ("channel_read_cursors", "read-cursor")
RAW_TEXT_SUFFIXES = (".sh", ".js", ".mjs", ".cjs", ".ts", ".tsx")
CONTAINERS = (ast.List, ast.Tuple, ast.Set, ast.Dict, ast.Starred, ast.JoinedStr,
              ast.FormattedValue, ast.BinOp, ast.IfExp, ast.keyword)


def _scanned_files() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
        capture_output=True, text=True, check=True, cwd=ROOT,
    ).stdout.splitlines()
    files = []
    for path in sorted(set(out)):
        top = path.split("/", 1)[0]
        if path == SELF or path.startswith("tests/"):
            continue
        if top in ("src", "plugin", "scripts") or "/" not in path:
            files.append(path)
    return files


def _docstring_ids(tree: ast.AST) -> set[int]:
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                ids.add(id(body[0].value))
    return ids


def _called_name(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


class FileIndex:
    """Parent links, enclosing scopes and name bindings for one parsed file."""

    def __init__(self, path: str, tree: ast.Module):
        self.path = path
        self.tree = tree
        self.parent: dict[int, ast.AST] = {}
        self.scope: dict[int, ast.AST] = {}
        self.qualname: dict[int, str] = {id(tree): "<module>"}
        self._index(tree, tree, "")

    def _index(self, node: ast.AST, scope: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            self.parent[id(child)] = node
            self.scope[id(child)] = scope
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = f"{prefix}{child.name}"
                self.qualname[id(child)] = name
                inner = child if not isinstance(child, ast.ClassDef) else scope
                self._index(child, inner, f"{name}.")
            else:
                self._index(child, scope, prefix)

    def scope_name(self, node: ast.AST) -> str:
        return self.qualname.get(id(self.scope.get(id(node), self.tree)), "<module>")

    def walk_scope(self, scope: ast.AST):
        """Nodes whose enclosing function scope is exactly ``scope``."""
        for node in ast.walk(scope):
            if node is not scope and self.scope.get(id(node)) is scope:
                yield node

    def bindings(self, name: str, scope: ast.AST) -> list[ast.AST]:
        """Statements or nodes that bind ``name`` in ``scope`` (module scope if unbound there)."""
        found = []
        for node in self.walk_scope(scope):
            if isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, (ast.Store, ast.Del)):
                found.append(self.parent[id(node)])
            elif isinstance(node, ast.arg) and node.arg == name:
                found.append(node)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                if any((alias.asname or alias.name.split(".")[0]) == name for alias in node.names):
                    found.append(node)
        if not found and scope is not self.tree:
            return self.bindings(name, self.tree)
        return found


def _launch_carriers(index: FileIndex, start: ast.AST, seen: set) -> list[ast.Call]:
    """Launch calls that ``start`` (a literal, a name load or a builder call) flows into."""
    node = start
    while True:
        parent = index.parent.get(id(node))
        if parent is None:
            return []
        if isinstance(parent, ast.Call):
            if node is parent.func:
                return []
            if _called_name(parent) in LAUNCHERS:
                return [parent]
            node = parent
            continue
        if isinstance(parent, CONTAINERS):
            node = parent
            continue
        break
    carriers: list[ast.Call] = []
    if isinstance(parent, (ast.Assign, ast.AnnAssign)) and node is parent.value:
        targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
        scope = index.scope.get(id(parent), index.tree)
        for target in targets:
            if not isinstance(target, ast.Name) or ("name", id(scope), target.id) in seen:
                continue
            seen.add(("name", id(scope), target.id))
            search = index.tree if scope is index.tree else scope
            for use in ast.walk(search):
                if isinstance(use, ast.Name) and use.id == target.id and isinstance(use.ctx, ast.Load):
                    carriers += _launch_carriers(index, use, seen)
    elif isinstance(parent, ast.Return):
        function = index.scope.get(id(parent))
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)) and ("builder", id(function)) not in seen:
            seen.add(("builder", id(function)))
            for use in ast.walk(index.tree):
                if isinstance(use, ast.Call) and _called_name(use) == function.name:
                    carriers += _launch_carriers(index, use, seen)
    return carriers


def _is_scrub_call(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Call) and _called_name(node) == SCRUB_CALL


def _env_from_scrub(index: FileIndex, call: ast.Call) -> bool:
    value = next((kw.value for kw in call.keywords if kw.arg == "env"), None)
    if _is_scrub_call(value):
        return True
    if not isinstance(value, ast.Name):
        return False
    scope = index.scope.get(id(call), index.tree)
    bindings = index.bindings(value.id, scope)
    return bool(bindings) and all(
        isinstance(b, (ast.Assign, ast.AnnAssign)) and _is_scrub_call(b.value) for b in bindings
    )


def _scrubs_before(index: FileIndex, call: ast.Call) -> bool:
    scope = index.scope.get(id(call), index.tree)
    return any(
        isinstance(node, ast.Call) and _called_name(node) == SELF_SCRUB_CALL and node.lineno < call.lineno
        for node in index.walk_scope(scope)
    )


def check_launches(index: FileIndex, docstrings: set[int], problems: list[str], seen_sites: Counter) -> int:
    """(a): every string naming the API module reaches a checked launch or is registered."""
    checked: set[int] = set()
    for node in ast.walk(index.tree):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and API_DOTTED in node.value and id(node) not in docstrings):
            continue
        site = (index.path, index.scope_name(node), node.value)
        carriers = _launch_carriers(index, node, set())
        if not carriers:
            if site in NOT_LAUNCHED:
                seen_sites[site] += 1
            else:
                problems.append(f"{index.path}:{node.lineno}: 提到 API 模块的字符串看不出由哪一处拉起；"
                                "拉起须带 env=scrub_session_env(...)，不拉起的用途登记进 NOT_LAUNCHED")
            continue
        for call in carriers:
            if id(call) in checked:
                continue
            checked.add(id(call))
            launch_site = (index.path, index.scope_name(call), node.value)
            if launch_site in IN_PROCESS:
                seen_sites[launch_site] += 1
                if not _scrubs_before(index, call):
                    problems.append(f"{index.path}:{call.lineno}: 进程内拉起 API 之前没有调用 {SELF_SCRUB_CALL}()")
            elif not _env_from_scrub(index, call):
                problems.append(f"{index.path}:{call.lineno}: 拉起 API 的 {_called_name(call)}() 没有带 "
                                f"env={SCRUB_CALL}(...)（或全部赋值都来自它的名字），"
                                "会把拉起者会话的凭据与身份带进 API")
    return len(checked)


def check_api_module(tree: ast.Module, problems: list[str]) -> None:
    """(b): the API module scrubs its own process before anything else runs."""
    body = list(tree.body)
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body.pop(0)
    while body and isinstance(body[0], ast.ImportFrom) and body[0].module == "__future__":
        body.pop(0)
    first = body[0] if body else None
    second = body[1] if len(body) > 1 else None
    imports_scrub = (isinstance(first, ast.ImportFrom) and first.module == "aiteam.session_env"
                     and any(alias.name == SELF_SCRUB_CALL and alias.asname is None for alias in first.names))
    calls_scrub = (isinstance(second, ast.Expr) and isinstance(second.value, ast.Call)
                   and isinstance(second.value.func, ast.Name) and second.value.func.id == SELF_SCRUB_CALL)
    if not (imports_scrub and calls_scrub):
        problems.append(f"{API_MODULE}: 首条语句须为 from aiteam.session_env import {SELF_SCRUB_CALL}，"
                        f"紧接着调用 {SELF_SCRUB_CALL}()（覆盖 aiteam up 与手工起服务）")


def check_api_imports(index: FileIndex, problems: list[str]) -> None:
    """(b): importing the API module scrubs the importer, so only the API package may import it."""
    if index.path.startswith(API_PACKAGE):
        return
    for node in ast.walk(index.tree):
        hit = False
        if isinstance(node, ast.Import):
            hit = any(alias.name == API_DOTTED for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            hit = node.module == API_DOTTED or (node.module == "aiteam.api"
                                                and any(alias.name == "app" for alias in node.names))
        if hit:
            problems.append(f"{index.path}:{node.lineno}: 在 API 进程之外 import 了 {API_DOTTED}；"
                            "导入它会清掉本进程的会话环境，拉起 API 应走子进程")


def check_scrub_module(problems: list[str], definitions: dict[str, list[str]]) -> None:
    """(c): the scrub list and the scrub functions."""
    path = ROOT / SCRUB_MODULE
    if not path.is_file():
        problems.append(f"{SCRUB_MODULE}: 缺失（剔除函数与必剔名单的唯一出处）")
        return
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=SCRUB_MODULE)
    literals: dict[str, set[str]] = {}
    functions: dict[str, ast.AST] = {}
    for node in tree.body:
        target = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target = node.targets[0].id
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            target = node.target.id
        if target in (PREFIX_LIST, NAME_LIST):
            literals[target] = {n.value for n in ast.walk(node.value)
                                if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        if isinstance(node, ast.FunctionDef):
            functions[node.name] = node
    missing_prefixes = REQUIRED_PREFIXES - literals.get(PREFIX_LIST, set())
    missing_names = REQUIRED_NAMES - literals.get(NAME_LIST, set())
    if missing_prefixes:
        problems.append(f"{SCRUB_MODULE}: {PREFIX_LIST} 缺必剔前缀 {sorted(missing_prefixes)}")
    if missing_names:
        problems.append(f"{SCRUB_MODULE}: {NAME_LIST} 缺必剔变量 {sorted(missing_names)}")
    test = functions.get(NAME_TEST)
    used = {n.id for n in ast.walk(test) if isinstance(n, ast.Name)} if test else set()
    if not {PREFIX_LIST, NAME_LIST} <= used:
        problems.append(f"{SCRUB_MODULE}: {NAME_TEST}() 须同时引用 {PREFIX_LIST} 与 {NAME_LIST}")
    for name in (SCRUB_CALL, SELF_SCRUB_CALL):
        function = functions.get(name)
        if function is None or not any(isinstance(n, ast.Call) and _called_name(n) == NAME_TEST
                                       for n in ast.walk(function)):
            problems.append(f"{SCRUB_MODULE}: {name}() 缺失或没有按 {NAME_TEST}() 剔除")
    # The Codex scripts load this file by path from their own tree, next to whatever
    # aiteam copy the interpreter has installed: it may import the standard library only.
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            modules = [("." * node.level) + (node.module or "")]
        else:
            continue
        for module in modules:
            top = module.split(".")[0]
            if module.startswith(".") or (top != "__future__" and top not in sys.stdlib_module_names):
                problems.append(f"{SCRUB_MODULE}:{node.lineno}: import {module}；剔除模块只许导入标准库"
                                "（Codex 脚本按路径加载它，不能依赖 aiteam 包或第三方包）")
    for name in (SCRUB_CALL, SELF_SCRUB_CALL, NAME_TEST):
        others = [p for p in definitions.get(name, []) if p != SCRUB_MODULE]
        if others:
            problems.append(f"{', '.join(others)}: 另定义了 {name}()，剔除函数只许一份（{SCRUB_MODULE}）")


def check_python_file(index: FileIndex, problems: list[str]) -> None:
    """(d), (e) and the unix socket part of item 1 for one parsed file."""
    key_file = _is_push_file(index.path) or index.path == KEY_FILE_OUTSIDE_PUSH
    for node in ast.walk(index.tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if TOKEN_NAME in node.value and index.path != SCRUB_MODULE:
                problems.append(f"{index.path}:{node.lineno}: 出现收件 token 变量名字面量；"
                                f"会话凭据只许在 {SCRUB_MODULE} 里按前缀剔除，别处不得读写")
            if key_file and (node.value.endswith(".key") or node.value == "auth"):
                problems.append(f"{index.path}:{node.lineno}: 出现 {node.value!r}；"
                                "OS 不读会话 .key 文件，也不发 auth 帧")
        if index.path.startswith(("src/", "plugin/")) and index.path != SOCKET_HOME:
            names = []
            if isinstance(node, ast.Attribute):
                names = [node.attr]
            elif isinstance(node, ast.Name):
                names = [node.id]
            elif isinstance(node, ast.ImportFrom):
                names = [alias.name for alias in node.names]
            for hit in SOCKET_NAMES.intersection(names):
                problems.append(f"{index.path}:{node.lineno}: 用了 {hit}；unix socket 只许出现在 {SOCKET_HOME}")


def _parse(path: str, problems: list[str], item: str) -> ast.Module | None:
    """The parsed file, or None with a problem said (a missing file is the caller's to judge)."""
    try:
        return ast.parse((ROOT / path).read_text(encoding="utf-8"), filename=path)
    except FileNotFoundError:
        return None
    except (OSError, SyntaxError, UnicodeError) as exc:
        problems.append(f"{path}: 无法解析（{type(exc).__name__}），I26 {item} 看不见它")
        return None


def _watermark_hits(path: str, tree: ast.Module, problems: list[str], why: str) -> None:
    """Item 7: the file never names the read-watermark writer, its table or its route."""
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Name):
            names = [node.id]
        elif isinstance(node, ast.Attribute):
            names = [node.attr]
        elif isinstance(node, ast.ImportFrom):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            names = [node.value] if node.value in WATERMARK_WRITERS else []
            names += [text for text in WATERMARK_TEXTS if text in node.value]
        for hit in sorted(set(names) & (WATERMARK_WRITERS | set(WATERMARK_TEXTS))):
            problems.append(f"{path}:{node.lineno}: 出现 {hit}；{why}")


def check_identity_files(problems: list[str]) -> int:
    """Item 7, identity part: the identity code never names the watermark writer; files checked."""
    for path in IDENTITY_FILES:
        if not (ROOT / path).is_file():
            problems.append(f"{path}: 缺失；身份模块的文件改名或拆分时同步改 IDENTITY_FILES，不得从 ⑦ 里漏掉")
            continue
        tree = _parse(path, problems, "⑦")
        if tree is not None:
            _watermark_hits(path, tree, problems, "身份模块只管名字归谁，"
                            "不写已读水位（水位只由 channel_read_ack 推进，键是被点名的名字）")
    return len(IDENTITY_FILES)


def _is_push_file(path: str) -> bool:
    return path == PUSH_STORE or (path.startswith(PUSH_PACKAGE) and path.endswith(".py"))


def _body(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.stmt]:
    """The function's statements after its docstring."""
    body = fn.body
    first = body[0] if body else None
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
        return body[1:]
    return body


def _calls(node: ast.AST) -> set[str]:
    return {_called_name(call) for call in ast.walk(node) if isinstance(call, ast.Call)}


def _returns_at_once(statement: ast.stmt) -> bool:
    """``if <switch test>: return`` with nothing else in either branch."""
    return (isinstance(statement, ast.If) and bool(_calls(statement.test) & SWITCH_TESTS)
            and not statement.orelse and len(statement.body) == 1
            and isinstance(statement.body[0], ast.Return)
            and (statement.body[0].value is None
                 or isinstance(statement.body[0].value, ast.Constant) and statement.body[0].value.value is None))


def _functions(tree: ast.Module) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    """Functions and methods by bare name (the last definition wins, as at run time)."""
    return {node.name: node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


def _transport_uses(node: ast.AST) -> list[str]:
    """Item 1: transport objects named, or transport functions called, in this node."""
    if isinstance(node, ast.Name) and node.id in TRANSPORT_NAMES:
        return [node.id]
    if isinstance(node, ast.Attribute) and node.attr in TRANSPORT_NAMES:
        return [node.attr]
    if isinstance(node, ast.ImportFrom):
        return [alias.name for alias in node.names if alias.name in TRANSPORT_NAMES]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in TRANSPORT_FUNCTIONS:
        return [f".{node.func.attr}()"]
    return []


def check_entry_callers(index: FileIndex, problems: list[str], callers: Counter,
                        transport_users: Counter) -> None:
    """Item 1: where the entry is called, and that transports are reached only inside the push code."""
    for node in ast.walk(index.tree):
        if isinstance(node, ast.Call) and _called_name(node) == PUSH_ENTRY:
            callers[(index.path, index.scope_name(node))] += 1
        if _is_push_file(index.path):
            continue
        for use in _transport_uses(node):
            if index.path in TRANSPORT_USERS:
                transport_users[index.path] += 1
            else:
                problems.append(f"{index.path}:{node.lineno}: 用了传输 {use}；传输只许在推送模块"
                                f"（{PUSH_PACKAGE}）里取用与调用，包外的用途登记在 TRANSPORT_USERS 并写理由")


def check_transport_users(problems: list[str], transport_users: Counter) -> None:
    """Item 1: each listed outside user still exists for its reason (an absent file is not yet built)."""
    for path in sorted(TRANSPORT_USERS):
        if (ROOT / path).is_file() and transport_users[path] == 0:
            problems.append(f"{path}: 登记在 TRANSPORT_USERS 但已不用传输，删掉这条登记")


def check_mcp_file(index: FileIndex, problems: list[str]) -> None:
    """Item 8: the tool surface imports no push module and names no switch endpoint."""
    if not index.path.startswith(MCP_PACKAGE):
        return
    for node in ast.walk(index.tree):
        modules: list[str] = []
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules = [node.module] + [f"{node.module}.{alias.name}" for alias in node.names]
        if any(module == push or module.startswith(push + ".") for module in modules for push in PUSH_MODULES):
            problems.append(f"{index.path}:{node.lineno}: import 了推送模块；工具面不得碰推送代码")
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and SWITCH_ROUTE_TEXT in node.value:
            problems.append(f"{index.path}:{node.lineno}: 出现开关接口路径 {node.value!r}；"
                            "推送开关不进工具面，agent 不能经工具开关唤醒能力")


def _check_entry_sites(trees: dict[str, ast.Module], problems: list[str], callers: Counter) -> None:
    """Item 1: the anchored push files exist, and the entry is called once in each registered function."""
    for path in (PUSH_ENTRY_FILE, PUSH_SWITCH_FILE, PUSH_OBSERVER_FILE, PUSH_TRANSPORT_FILE, PUSH_STORE):
        if path not in trees:
            problems.append(f"{path}: 缺失；推送代码改名或拆分时同步改本机检的锚点，不得从 I26 里漏掉")
    for site in sorted(set(callers) | PUSH_ENTRY_CALLERS):
        if site not in PUSH_ENTRY_CALLERS:
            problems.append(f"{site[0]} {site[1]}: 调用了推送入口 {PUSH_ENTRY}；入口只许在 "
                            "PUSH_ENTRY_CALLERS 登记的函数里调用（现在只有 send_channel_message）")
        elif callers[site] != 1:
            problems.append(f"{site[0]} {site[1]}: 推送入口被调用 {callers[site]} 次，应恰好 1 次")


def _background_hits(node: ast.AST) -> list[str]:
    """Item 6: what in this node starts background work, polls or retries."""
    hits: list[str] = []
    if isinstance(node, ast.Import):
        hits = [alias.name for alias in node.names if alias.name.split(".")[0] in PUSH_FORBIDDEN_IMPORTS]
    elif isinstance(node, ast.ImportFrom):
        hits = [node.module] if node.module and node.module.split(".")[0] in PUSH_FORBIDDEN_IMPORTS else []
        if node.module == "asyncio" and any(alias.name == "sleep" for alias in node.names):
            hits.append("asyncio.sleep")
    elif isinstance(node, ast.While):
        hits = ["while 循环"]
    elif (isinstance(node, ast.Attribute) and node.attr == "sleep"
          and isinstance(node.value, ast.Name) and node.value.id == "asyncio"):
        hits = ["asyncio.sleep"]
    return hits


def _check_caps(path: str, tree: ast.Module, problems: list[str], defined: Counter) -> None:
    """Item 6: each module-level limit is a number literal within its cap."""
    caps = PUSH_CAPS | TRANSPORT_CAPS
    for statement in tree.body:
        targets = statement.targets if isinstance(statement, ast.Assign) else (
            [statement.target] if isinstance(statement, ast.AnnAssign) else [])
        for target in targets:
            if not (isinstance(target, ast.Name) and target.id in caps):
                continue
            defined[target.id] += 1
            value, cap = statement.value, caps[target.id]
            if not (isinstance(value, ast.Constant) and type(value.value) in (int, float)):
                problems.append(f"{path}:{statement.lineno}: {target.id} 不是数字字面量；上限只能写成字面量")
            elif not 0 < value.value <= cap:
                problems.append(f"{path}:{statement.lineno}: {target.id} = {value.value}，应在 (0, {cap}] 之内")


def _check_switch_file(switches: ast.Module, problems: list[str]) -> None:
    """Item 5: the defaults are boolean literals and the switch tests exist."""
    literal = {target.id for statement in switches.body if isinstance(statement, ast.Assign)
               and isinstance(statement.value, ast.Constant) and isinstance(statement.value.value, bool)
               for target in statement.targets if isinstance(target, ast.Name)}
    for name in SWITCH_DEFAULTS:
        if name not in literal:
            problems.append(f"{PUSH_SWITCH_FILE}: {name} 不是模块级布尔字面量；开关缺省值只能写成字面量")
    missing = SWITCH_TESTS - set(_functions(switches))
    if missing:
        problems.append(f"{PUSH_SWITCH_FILE}: 缺少开关判断函数 {sorted(missing)}")


def _check_switch_first(trees: dict[str, ast.Module], problems: list[str]) -> None:
    """Item 5: the entry and the observer recorders return at once when nothing is live."""
    entry = trees.get(PUSH_ENTRY_FILE)
    if entry is not None:
        function = _functions(entry).get(PUSH_ENTRY)
        body = _body(function) if function is not None else []
        if not body or not _returns_at_once(body[0]):
            problems.append(f"{PUSH_ENTRY_FILE}: {PUSH_ENTRY} 的第一条语句应是开关与可用性判断"
                            "（if not live(): return），都关或不可用时直接返回")
    observer = trees.get(PUSH_OBSERVER_FILE)
    if observer is not None:
        functions = _functions(observer)
        for name in OBSERVER_RECORDERS:
            body = _body(functions[name]) if name in functions else []
            if not body or not _returns_at_once(body[0]):
                problems.append(f"{PUSH_OBSERVER_FILE}: {name} 的第一条语句应是开关判断，都关或不可用时直接返回")


def _check_delivery(trees: dict[str, ast.Module], deliveries: list[tuple[str, ast.Call]],
                    problems: list[str]) -> None:
    """Items 1 and 5: one transport call, in the entry file, after a second switch test."""
    entry = trees.get(PUSH_ENTRY_FILE)
    if len(deliveries) != 1 or deliveries[0][0] != PUSH_ENTRY_FILE:
        places = ", ".join(f"{path}:{node.lineno}" for path, node in deliveries) or "无"
        problems.append(f"传输调用 .{TRANSPORT_CALL}() 应恰好 1 处、在 {PUSH_ENTRY_FILE}（现在：{places}）")
        return
    if entry is None:
        return
    call = deliveries[0][1]
    holder = next((fn for fn in _functions(entry).values()
                   if fn.lineno <= call.lineno <= (fn.end_lineno or fn.lineno)), None)
    before = [node for node in ast.walk(holder) if isinstance(node, ast.Call)
              and _called_name(node) in SWITCH_TESTS and node.lineno < call.lineno] if holder else []
    if not before:
        problems.append(f"{PUSH_ENTRY_FILE}:{call.lineno}: 传输调用之前没有再查一次开关；"
                        "判定之后关掉开关的，要记 switched_off、不投")


def check_push_code(trees: dict[str, ast.Module], problems: list[str], callers: Counter) -> int:
    """Items 1, 5, 6 and 7 over the push code; returns how many files it checked."""
    _check_entry_sites(trees, problems, callers)
    defined: Counter = Counter()
    deliveries: list[tuple[str, ast.Call]] = []
    for path, tree in sorted(trees.items()):
        _watermark_hits(path, tree, problems, "推送代码不写已读水位（水位只由 channel_read_ack 推进）")
        for node in ast.walk(tree):
            for hit in _background_hits(node):
                problems.append(f"{path}:{node.lineno}: 用了 {hit}；推送代码不起后台、不轮询、不重试")
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and _called_name(node) == TRANSPORT_CALL):
                deliveries.append((path, node))
        _check_caps(path, tree, problems, defined)
    for name in PUSH_CAPS:
        if defined[name] != 1:
            problems.append(f"推送代码里 {name} 定义了 {defined[name]} 次，应恰好 1 次（模块级数字字面量）")
    for name in TRANSPORT_CAPS:
        if defined[name] > 1:
            problems.append(f"推送代码里 {name} 定义了 {defined[name]} 次，至多 1 次（模块级数字字面量）")
    if PUSH_SWITCH_FILE in trees:
        _check_switch_file(trees[PUSH_SWITCH_FILE], problems)
    _check_switch_first(trees, problems)
    _check_delivery(trees, deliveries, problems)
    return len(trees)


def main() -> int:
    problems: list[str] = []
    definitions: dict[str, list[str]] = {}
    seen_sites: Counter = Counter()
    callers: Counter = Counter()
    transport_users: Counter = Counter()
    push_trees: dict[str, ast.Module] = {}
    launches = parsed = 0
    for path in _scanned_files():
        full = ROOT / path
        if path.endswith(RAW_TEXT_SUFFIXES):
            try:
                text = full.read_text(encoding="utf-8", errors="replace")
            except FileNotFoundError:
                continue
            if TOKEN_NAME in text:
                problems.append(f"{path}: 出现收件 token 变量名；会话凭据只许在 {SCRUB_MODULE} 里按前缀剔除")
            continue
        if not path.endswith(".py"):
            continue
        try:
            tree = ast.parse(full.read_text(encoding="utf-8"), filename=path)
        except FileNotFoundError:
            continue
        except (OSError, SyntaxError, UnicodeError) as exc:
            problems.append(f"{path}: 无法解析（{type(exc).__name__}），I26 看不见它")
            continue
        parsed += 1
        index = FileIndex(path, tree)
        docstrings = _docstring_ids(tree)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in (
                    SCRUB_CALL, SELF_SCRUB_CALL, NAME_TEST):
                definitions.setdefault(node.name, []).append(path)
        launches += check_launches(index, docstrings, problems, seen_sites)
        check_api_imports(index, problems)
        check_python_file(index, problems)
        check_entry_callers(index, problems, callers, transport_users)
        check_mcp_file(index, problems)
        if _is_push_file(path):
            push_trees[path] = tree
        if path == API_MODULE:
            check_api_module(tree, problems)
    if not (ROOT / API_MODULE).is_file():
        problems.append(f"{API_MODULE}: 缺失")
    check_scrub_module(problems, definitions)
    identity_files = check_identity_files(problems)
    push_files = check_push_code(push_trees, problems, callers)
    check_transport_users(problems, transport_users)
    for site in sorted(set(NOT_LAUNCHED) | IN_PROCESS):
        if seen_sites[site] == 0:
            problems.append(f"{site[0]} {site[1]}: 登记项已找不到对应的 API 模块字符串，删掉这条登记")
        elif seen_sites[site] > 1:
            problems.append(f"{site[0]} {site[1]}: 登记项 {site[2]!r} 命中 {seen_sites[site]} 处；"
                            "一条登记只覆盖一个字符串，多出的那处要么带剔除后的环境拉起，要么单独登记")
    if problems:
        print("\n".join(problems))
        return 1
    print(f"{parsed} 个 .py 文件，{launches} 处拉起 API 全部带剔除后的环境，API 模块首句自清；"
          f"必剔名单齐全，token 变量名零外引；unix socket 只在 CC 传输；身份模块 {identity_files} 个文件不写水位；"
          f"推送代码 {push_files} 个文件：入口唯一调用点、开关判断在前、无后台无重试、常量有上限、"
          "不写水位、工具面不开口")
    return 0


if __name__ == "__main__":
    sys.exit(main())

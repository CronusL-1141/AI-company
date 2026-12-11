#!/usr/bin/env python3
"""I26 - wake push construction gate (syntax-level, tracked and untracked files).

Spec: docs/wake-layer-relocation-design.md, section 8 (the I26 items) and
section 2.3 (batch 0: what the API must not inherit from the session that
starts it). This file holds items 1 to 10.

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
Item 3 - what a push delivers is the template and nothing else.
  The template function render() in wake_push/template.py takes exactly the five
  inputs of design section 5.3 (channel, unread, from_host, number, language). In
  the push package it is called once: as "return render(...)" in text_for(). In the
  Claude Code transport the bytes reach the socket only through _write(): every
  .write() call there sits in _write() and writes its line parameter, the
  socket is opened only there, and every _write() call passes a direct
  frame_bytes(...) call whose argument is a name the same function assigned only
  from text_for(). In the Codex transport the text item of the command (item 9) is
  a parameter of the function that starts the child, never rebound there; that
  function is only ever called, and every call passes there a name its own
  function assigned only from text_for().
  The template and the two transports never use a name, attribute, parameter or
  keyword called content, sender, metadata, mentions, name, base_name or task_id.
Item 4 - the frame's shape. The Claude Code transport has exactly one dict literal
  with a "type", "message" or "content" key, inside frame_bytes(): its keys are exactly
  {"type", "message"} and "message" is a dict literal with exactly {"content"}; no
  dict() call; no "from", "from-mode", "priority", "msg_id" or "auth" literal, none
  of them quoted inside a longer literal, and no literal ending in ".key".
Item 9 - the Codex transport's command (CODEX_TRANSPORT, which must exist; design
  section 5.4). The file starts exactly one process, with
  asyncio.create_subprocess_exec (never a shell, no shell= anywhere), stdin
  DEVNULL, its arguments one starred name bound once, in that function, to a
  list literal of exactly six items: the program (not a literal), "queue",
  "--thread", the thread id, "--message", the text (neither a literal). No string
  other than a docstring starts with "--resume" or "--remote" (the transport never
  resumes a thread or reaches a server for the user). An asyncio.timeout() call
  takes its time limit, QUEUE_TIMEOUT_SECONDS, and that name is bound once, in
  the Codex file at module level, to a number literal within its item 6 cap: a
  definition moved to another file, or a local of the same name, fails.
Item 10 - the display number is for display. In the push package display_number()
  is referenced once, called as a direct argument of that render() call. The
  sending session's id (from_session, from a header anyone can forge) is read only
  as display_number()'s argument or handed on as it is under the same keyword
  (the entry builds the Push with from_session=origin.from_session); nothing
  slices, tests, converts or rebinds it. Inside render() the number parameter is
  only tested for presence, matched with .fullmatch() and printed: never compared,
  indexed or passed on.
Item 5 - the switch is read first. The two switch defaults are module-level
  boolean literals; the first statement of the entry, and of both observer
  recorders (observe, observe_turn), returns at once when nothing is live; the
  function that calls the transport reads the switch again before the call.
Item 6 - no background, no retry, bounded. The push code imports none of
  threading, sched, multiprocessing, subprocess or concurrent, and holds no
  while loop and no asyncio.sleep; each limit in PUSH_CAPS, the two transports'
  time limits among them (Claude Code 3 s, Codex 20 s), is defined exactly once
  as a module-level number literal within its cap.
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
reaches no launch at all fails the check rather than slipping through. Items 3, 4,
9 and 10 follow names within one function: text handed over through an attribute, a
container or another module, keys added to the frame with a method call, and
values built at runtime are left to review and to the transport tests, which
compare the received bytes with the template's output.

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
# The Claude Code transport is the one file allowed a unix socket.
CC_TRANSPORT = PUSH_PACKAGE + "claude_code.py"
CODEX_TRANSPORT = PUSH_PACKAGE + "codex.py"
SOCKET_HOME = CC_TRANSPORT
KEY_FILE_OUTSIDE_PUSH = "src/aiteam/api/session_registry.py"

# Items 3, 4 and 10: the template and the Claude Code transport (design section 5.3, 5.2).
TEMPLATE_FILE = PUSH_PACKAGE + "template.py"
TEMPLATE_FUNCTION = "render"
TEMPLATE_PARAMS = ("channel", "unread", "from_host", "number", "language")
NUMBER_PARAM = "number"
TEXT_FUNCTION = "text_for"
NUMBER_FUNCTION = "display_number"
NUMBER_SOURCE = "from_session"
CC_FRAME = "frame_bytes"
CC_WRITE = "_write"
OTHERS_TEXT = frozenset({"content", "sender", "metadata", "mentions", "name", "base_name", "task_id"})
FRAME_KEYS = frozenset({"type", "message", "content"})
FRAME_FORBIDDEN = ("from", "from-mode", "priority", "msg_id", "auth")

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
    "WRITE_BUDGET_S": 3,  # Claude Code transport: connect plus write (design: 2)
    "QUEUE_TIMEOUT_SECONDS": 20,  # Codex transport: one codex queue (design: 15)
    "TAKEOVER_WINDOW_HOURS": 24,  # how long a send keeps the conversation (design: 12)
    "BUDGET_ATTEMPTS": 10,  # attempts at one session per budget window (design: 6)
    "FANOUT_CAP": 4,  # sessions one message pushes to
    "MERGE_MINUTES": 60,  # an unread push holds the next one this long (design: 30)
    "WAIT_FALLBACK_MINUTES": 15,  # a channel_wait in flight without readable arguments (design: 10)
    "WAIT_TIMEOUT_MAX_SECONDS": 7200,  # channel_wait's own timeout_seconds limit
    "WAIT_IO_MAX_SECONDS": 60,  # channel_wait's own io_timeout_seconds limit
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
# Item 9: the Codex transport's command. The list the child is started with; None is a
# position that must not be a literal (the last one is the text, item 3).
CODEX_ARGV = (None, "queue", "--thread", None, "--message", None)
CODEX_FORBIDDEN_FLAGS = ("--resume", "--remote")
CODEX_TIMEOUT = "QUEUE_TIMEOUT_SECONDS"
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


def _is_number(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and type(node.value) in (int, float)


def _check_caps(path: str, tree: ast.Module, problems: list[str], defined: Counter) -> None:
    """Item 6: each module-level limit is a number literal within its cap."""
    for statement in tree.body:
        targets = statement.targets if isinstance(statement, ast.Assign) else (
            [statement.target] if isinstance(statement, ast.AnnAssign) else [])
        for target in targets:
            if not (isinstance(target, ast.Name) and target.id in PUSH_CAPS):
                continue
            defined[target.id] += 1
            value, cap = statement.value, PUSH_CAPS[target.id]
            if not _is_number(value):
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
    if PUSH_SWITCH_FILE in trees:
        _check_switch_file(trees[PUSH_SWITCH_FILE], problems)
    _check_switch_first(trees, problems)
    _check_delivery(trees, deliveries, problems)
    return len(trees)


def _function(index: FileIndex, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    """The module-level function ``name`` of a file, or None."""
    return next((node for node in index.tree.body
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name), None)


def _enclosing_function(index: FileIndex, node: ast.AST) -> ast.AST | None:
    scope = index.scope.get(id(node))
    return scope if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)) else None


def _references(index: FileIndex, name: str) -> list[ast.AST]:
    """Loads of ``name`` as a bare name or an attribute."""
    return [node for node in ast.walk(index.tree)
            if (isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Load))
            or (isinstance(node, ast.Attribute) and node.attr == name and isinstance(node.ctx, ast.Load))]


def _is_call_of(node: ast.AST | None, name: str) -> bool:
    if isinstance(node, ast.Await):
        node = node.value
    return isinstance(node, ast.Call) and _called_name(node) == name


def _is_argument_of(index: FileIndex, node: ast.AST, call: ast.Call) -> bool:
    """Whether ``node`` is one of ``call``'s arguments itself (positional or keyword value)."""
    parent = index.parent.get(id(node))
    return parent is call and node is not call.func or (isinstance(parent, ast.keyword)
                                                         and index.parent.get(id(parent)) is call)


def _all_bound_from(index: FileIndex, name: ast.Name, producer: str) -> bool:
    """Whether every binding of ``name`` in its function assigns a direct (awaited) ``producer(...)`` call."""
    function = _enclosing_function(index, name)
    if function is None:
        return False
    bindings = index.bindings(name.id, function)
    return bool(bindings) and all(
        isinstance(b, (ast.Assign, ast.AnnAssign)) and _is_call_of(b.value, producer)
        and (not isinstance(b, ast.Assign) or all(isinstance(t, ast.Name) for t in b.targets))
        for b in bindings)


def _check_template(index: FileIndex, problems: list[str]) -> ast.Call | None:
    """Item 3: render() takes the five inputs; the one call of it, returned by text_for()."""
    render = _function(index, TEMPLATE_FUNCTION)
    if render is None:
        problems.append(f"{TEMPLATE_FILE}: 缺少模板函数 {TEMPLATE_FUNCTION}()（I26 ③ 的锚点）")
        return None
    args = render.args
    params = tuple(a.arg for a in args.posonlyargs + args.args)
    if params != TEMPLATE_PARAMS or args.vararg or args.kwarg or args.kwonlyargs:
        problems.append(f"{TEMPLATE_FILE}:{render.lineno}: {TEMPLATE_FUNCTION}() 的形参须恰为 "
                        f"{', '.join(TEMPLATE_PARAMS)}（设计 §5.3 的五个），现为 {params}")
    text_for = _function(index, TEXT_FUNCTION)
    if text_for is None:
        problems.append(f"{TEMPLATE_FILE}: 缺少 {TEXT_FUNCTION}()（两个传输取投递正文的唯一入口）")
        return None
    returned = [node.value for node in index.walk_scope(text_for)
                if isinstance(node, ast.Return) and _is_call_of(node.value, TEMPLATE_FUNCTION)]
    return returned[0] if len(returned) == 1 else None


def _check_number_uses(index: FileIndex, problems: list[str]) -> None:
    """Item 10, inside render(): the number is tested for presence, matched and printed, nothing else."""
    render = _function(index, TEMPLATE_FUNCTION)
    if render is None:
        return
    for node in ast.walk(render):
        if not (isinstance(node, ast.Name) and node.id == NUMBER_PARAM and isinstance(node.ctx, ast.Load)):
            continue
        parent = index.parent.get(id(node))
        allowed = (isinstance(parent, (ast.BoolOp, ast.FormattedValue))
                   or (isinstance(parent, ast.UnaryOp) and isinstance(parent.op, ast.Not))
                   or (isinstance(parent, (ast.If, ast.IfExp, ast.While)) and node is parent.test)
                   or (isinstance(parent, ast.Call) and node in parent.args and isinstance(parent.func, ast.Attribute)
                       and parent.func.attr == "fullmatch"))
        if not allowed:
            problems.append(f"{TEMPLATE_FILE}:{node.lineno}: 显示编号在 {TEMPLATE_FUNCTION}() 里只许判有无、"
                            ".fullmatch() 校验与原样印出，不得比较、下标、转手或据它查表")


def _session_id_passed_on(index: FileIndex, node: ast.AST) -> bool:
    """Item 10: a read of the session id is display_number()'s argument, or handed on as it is."""
    parent = index.parent.get(id(node))
    if isinstance(parent, ast.keyword):
        return parent.arg == NUMBER_SOURCE
    return isinstance(parent, ast.Call) and _called_name(parent) == NUMBER_FUNCTION and node in parent.args


def check_push_package(push: dict[str, FileIndex], problems: list[str]) -> int:
    """Items 3 and 10 across the push package; item 4 and the CC half of 3 in the CC transport."""
    template = push.get(TEMPLATE_FILE)
    if template is None:
        problems.append(f"{TEMPLATE_FILE}: 缺失（模板函数与显示编号的唯一出处，I26 ③ ⑩）")
        return 0
    render_call = _check_template(template, problems)
    render_refs = [(index, node) for index in push.values() for node in _references(index, TEMPLATE_FUNCTION)]
    if render_call is None or len(render_refs) != 1 or render_refs[0][1] is not render_call.func:
        for index, node in render_refs:
            problems.append(f"{index.path}:{node.lineno}: {TEMPLATE_FUNCTION}() 在推送模块里只许出现一处："
                            f"{TEXT_FUNCTION}() 里的 return {TEMPLATE_FUNCTION}(...)")
        if not render_refs:
            problems.append(f"{TEMPLATE_FILE}: {TEXT_FUNCTION}() 须 return {TEMPLATE_FUNCTION}(...)")
    number_refs = [(index, node) for index in push.values() for node in _references(index, NUMBER_FUNCTION)]
    if not (render_call is not None and len(number_refs) == 1 and number_refs[0][0] is template
            and _is_argument_of(template, template.parent.get(id(number_refs[0][1])), render_call)):
        problems.append(f"{TEMPLATE_FILE}: {NUMBER_FUNCTION}() 在推送模块里须恰被调用一次，且直接作为 "
                        f"{TEXT_FUNCTION}() 里那次 {TEMPLATE_FUNCTION}() 调用的实参（现有 {len(number_refs)} 处引用）")
    for index, node in [(i, n) for i in push.values() for n in _references(i, NUMBER_SOURCE)]:
        if not _session_id_passed_on(index, node):
            problems.append(f"{index.path}:{node.lineno}: {NUMBER_SOURCE} 只许作 {NUMBER_FUNCTION}() 的实参，"
                            f"或原样作同名关键字实参 {NUMBER_SOURCE}=... 转交（会话头谁都能伪造，只用来显示）")
    _check_number_uses(template, problems)
    for index in (template, push.get(CC_TRANSPORT), push.get(CODEX_TRANSPORT)):
        if index is not None:
            _check_others_text(index, problems)
    transport = push.get(CC_TRANSPORT)
    if transport is None:
        problems.append(f"{CC_TRANSPORT}: 缺失（Claude Code 传输，I26 ③ ④ 的锚点）")
        return 1
    _check_cc_body(transport, problems)
    _check_cc_frame(transport, problems)
    return 2


def _check_others_text(index: FileIndex, problems: list[str]) -> None:
    """Item 3: no name of what someone else wrote appears in the template or a transport."""
    for node in ast.walk(index.tree):
        names = []
        if isinstance(node, ast.Name):
            names = [node.id]
        elif isinstance(node, ast.Attribute):
            names = [node.attr]
        elif isinstance(node, ast.arg):
            names = [node.arg]
        elif isinstance(node, ast.keyword) and node.arg:
            names = [node.arg]
        for hit in OTHERS_TEXT.intersection(names):
            problems.append(f"{index.path}:{node.lineno}: 出现 {hit}；模板与传输只碰模板的五个输入，"
                            "不碰正文、发件人、会话名或任务名")


def _check_cc_body(index: FileIndex, problems: list[str]) -> None:
    """Item 3, transport half: socket bytes come only from _write's line, built by frame_bytes(text_for(...))."""
    write = _function(index, CC_WRITE)
    frame_param = write.args.args[1].arg if write is not None and len(write.args.args) == 2 else None
    if frame_param is None:
        problems.append(f"{CC_TRANSPORT}: 缺少 {CC_WRITE}(socket_path, line)（唯一往 socket 写字节的函数）")
        return
    writes = 0
    for node in ast.walk(index.tree):
        if not isinstance(node, ast.Call):
            continue
        name = _called_name(node)
        inside = _enclosing_function(index, node) is write
        if name in ("write", "writelines", "sendall", "send", "sendto", "sendmsg"):
            ok = (inside and name == "write" and len(node.args) == 1 and not node.keywords
                  and isinstance(node.args[0], ast.Name) and node.args[0].id == frame_param)
            if not ok:
                problems.append(f"{CC_TRANSPORT}:{node.lineno}: 往 socket 写的只许是 {CC_WRITE}() 里的 "
                                f"{frame_param} 形参")
        elif name in SOCKET_NAMES and not inside:
            problems.append(f"{CC_TRANSPORT}:{node.lineno}: 只许在 {CC_WRITE}() 里连 socket")
        elif name == CC_WRITE:
            writes += 1
            frame = node.args[1] if len(node.args) == 2 and not node.keywords else None
            text = frame.args[0] if (_is_call_of(frame, CC_FRAME) and len(frame.args) == 1
                                     and not frame.keywords) else None
            if not (isinstance(text, ast.Name) and _all_bound_from(index, text, TEXT_FUNCTION)):
                problems.append(f"{CC_TRANSPORT}:{node.lineno}: {CC_WRITE}() 的帧须是 {CC_FRAME}(text) 的直接调用，"
                                f"text 是本函数里只由 {TEXT_FUNCTION}() 赋值的名字")
        elif name == CC_FRAME and not _is_call_of(index.parent.get(id(node)), CC_WRITE):
            problems.append(f"{CC_TRANSPORT}:{node.lineno}: {CC_FRAME}() 只许直接作 {CC_WRITE}() 的实参")
    if writes == 0:
        problems.append(f"{CC_TRANSPORT}: 没有调用 {CC_WRITE}()，I26 ③ 无从核对")


def _check_cc_frame(index: FileIndex, problems: list[str]) -> None:
    """Item 4: one frame dict literal of exactly {type, message{content}}; no extra keys or auth."""
    frames = []
    for node in ast.walk(index.tree):
        if isinstance(node, ast.Dict):
            keys = {k.value for k in node.keys if isinstance(k, ast.Constant)}
            if keys & FRAME_KEYS or None in node.keys:
                frames.append(node)
        elif isinstance(node, ast.Call) and _called_name(node) == "dict":
            problems.append(f"{CC_TRANSPORT}:{node.lineno}: 不得用 dict() 构造；帧只许是一个字典字面量")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
            if text in FRAME_FORBIDDEN or text.endswith(".key") or any(f'"{key}"' in text for key in FRAME_FORBIDDEN):
                problems.append(f"{CC_TRANSPORT}:{node.lineno}: 出现 {text[:40]!r}；帧只有 type 与 message.content，"
                                "不带 auth、from、from-mode、priority、msg_id，不读 .key")
    outer = [node for node in frames if {k.value for k in node.keys if isinstance(k, ast.Constant)} & {"type"}]
    shape_ok = len(outer) == 1 and len(frames) == 2
    if shape_ok:
        frame = outer[0]
        keys = [k.value if isinstance(k, ast.Constant) else None for k in frame.keys]
        message = dict(zip(keys, frame.values)).get("message")
        inner_keys = ([k.value if isinstance(k, ast.Constant) else None for k in message.keys]
                      if isinstance(message, ast.Dict) else None)
        shape_ok = (sorted(map(str, keys)) == ["message", "type"] and inner_keys == ["content"]
                    and message in frames and _enclosing_function(index, frame) is _function(index, CC_FRAME))
    if not shape_ok:
        lines = ", ".join(str(node.lineno) for node in frames) or "无"
        problems.append(f"{CC_TRANSPORT}: 帧须恰为 {CC_FRAME}() 里的一个字典字面量，键恰为 type、message，"
                        f"message 的键恰为 content（相关字典字面量所在行：{lines}）")


def _codex_argv(index: FileIndex, launch: ast.Call) -> ast.List | None:
    """The list literal the launch is started with: ``*name``, that name bound once in its scope."""
    if len(launch.args) != 1 or not isinstance(launch.args[0], ast.Starred):
        return None
    name = launch.args[0].value
    if not isinstance(name, ast.Name):
        return None
    bindings = index.bindings(name.id, index.scope.get(id(launch), index.tree))
    if len(bindings) != 1 or not isinstance(bindings[0], ast.Assign) or len(bindings[0].targets) != 1:
        return None
    value = bindings[0].value
    return value if isinstance(value, ast.List) else None


def _codex_argv_problem(argv: ast.List | None) -> str | None:
    if argv is None:
        return "子进程参数不是同一函数内只赋值一次的列表字面量（*argv）"
    shape = [None if not isinstance(item, ast.Constant) else item.value for item in argv.elts]
    if len(argv.elts) != len(CODEX_ARGV) or any(isinstance(item, ast.Starred) for item in argv.elts):
        return f"子进程参数须恰为 {len(CODEX_ARGV)} 项：程序、queue、--thread、线程 id、--message、正文"
    for position, (expected, item) in enumerate(zip(CODEX_ARGV, argv.elts)):
        if expected is None and isinstance(item, ast.Constant):
            return f"子进程参数第 {position} 项不得是字面量（程序路径、线程 id 与正文都由代码给出）"
        if expected is not None and shape[position] != expected:
            return f"子进程参数第 {position} 项须为 {expected!r}"
    return None


def _check_codex_text(index: FileIndex, launch: ast.Call, argv: ast.List, problems: list[str]) -> None:
    """Item 3, Codex half: the command's text is a parameter fed only from text_for() by every caller."""
    launcher, text = _enclosing_function(index, launch), argv.elts[-1]
    params = [a.arg for a in launcher.args.posonlyargs + launcher.args.args] if launcher is not None else []
    if not (isinstance(text, ast.Name) and text.id in params
            and [type(b) for b in index.bindings(text.id, launcher)] == [ast.arg]):
        problems.append(f"{CODEX_TRANSPORT}:{launch.lineno}: 命令里的正文须是拉起子进程那个函数的形参，"
                        "在函数里不再赋值")
        return
    position, where = params.index(text.id), f"{launcher.name}() 的 {text.id}"
    refs = _references(index, launcher.name)
    for ref in refs:
        call = index.parent.get(id(ref))
        if not (isinstance(call, ast.Call) and call.func is ref):
            problems.append(f"{CODEX_TRANSPORT}:{ref.lineno}: {launcher.name} 只许被直接调用，不得转手")
            continue
        given = next((kw.value for kw in call.keywords if kw.arg == text.id), None)
        if given is None and len(call.args) > position and not any(isinstance(a, ast.Starred) for a in call.args):
            given = call.args[position]
        if not (isinstance(given, ast.Name) and _all_bound_from(index, given, TEXT_FUNCTION)):
            problems.append(f"{CODEX_TRANSPORT}:{call.lineno}: {where} 须是本函数里只由 {TEXT_FUNCTION}() 赋值的名字")
    if not refs:
        problems.append(f"{CODEX_TRANSPORT}: 没有调用 {launcher.name}()，I26 ③ 无从核对")


def check_codex_command(codex: FileIndex | None, problems: list[str]) -> None:
    """Item 9: the shape of the one ``codex queue`` the Codex transport runs; item 3's Codex half."""
    if codex is None:
        problems.append(f"{CODEX_TRANSPORT}: 缺失；Codex 传输改名或拆分时同步改 CODEX_TRANSPORT，不得从 ③ ⑨ 里漏掉")
        return
    docstrings = _docstring_ids(codex.tree)
    launches = [node for node in ast.walk(codex.tree)
                if isinstance(node, ast.Call) and _called_name(node) in LAUNCHERS]
    for node in ast.walk(codex.tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings \
                and node.value.startswith(CODEX_FORBIDDEN_FLAGS):
            problems.append(f"{CODEX_TRANSPORT}:{node.lineno}: 出现 {node.value!r}；"
                            "Codex 传输不替用户恢复线程、不连服务端")
        if isinstance(node, ast.keyword) and node.arg == "shell":
            problems.append(f"{CODEX_TRANSPORT}:{node.value.lineno}: 出现 shell= 参数；codex queue 不经 shell")
    if len(launches) != 1 or _called_name(launches[0]) != "create_subprocess_exec":
        names = [_called_name(node) for node in launches]
        problems.append(f"{CODEX_TRANSPORT}: 须恰有一处 create_subprocess_exec 拉起子进程（现有 {names}）")
    else:
        launch = launches[0]
        argv = _codex_argv(codex, launch)
        problem = _codex_argv_problem(argv)
        if problem is not None:
            problems.append(f"{CODEX_TRANSPORT}:{launch.lineno}: {problem}")
        else:
            _check_codex_text(codex, launch, argv, problems)
        stdin = next((kw.value for kw in launch.keywords if kw.arg == "stdin"), None)
        if not (isinstance(stdin, ast.Attribute) and stdin.attr == "DEVNULL"):
            problems.append(f"{CODEX_TRANSPORT}:{launch.lineno}: 子进程的 stdin 须接空（asyncio.subprocess.DEVNULL）")
    _check_codex_timeout(codex, problems)


def _check_codex_timeout(codex: FileIndex, problems: list[str]) -> None:
    """Item 9: asyncio.timeout() takes the Codex file's own module-level literal, within its item 6 cap."""
    uses = [arg for node in ast.walk(codex.tree) if isinstance(node, ast.Call) and _called_name(node) == "timeout"
            for arg in node.args if isinstance(arg, ast.Name) and arg.id == CODEX_TIMEOUT]
    if not uses:
        problems.append(f"{CODEX_TRANSPORT}: 没有 asyncio.timeout({CODEX_TIMEOUT}) 限住子进程")
    cap = PUSH_CAPS[CODEX_TIMEOUT]
    for use in uses:
        bindings = codex.bindings(CODEX_TIMEOUT, codex.scope.get(id(use), codex.tree))
        binding = bindings[0] if len(bindings) == 1 else None
        literal = (isinstance(binding, ast.Assign) and codex.scope.get(id(binding)) is codex.tree
                   and _is_number(binding.value) and 0 < binding.value.value <= cap)
        if not literal:
            problems.append(f"{CODEX_TRANSPORT}:{use.lineno}: asyncio.timeout() 用的 {CODEX_TIMEOUT} 须是本文件模块级"
                            f"只赋值一次的数字字面量，在 (0, {cap}] 之内（不是别处的定义或函数里的同名变量）")


def main() -> int:
    problems: list[str] = []
    definitions: dict[str, list[str]] = {}
    seen_sites: Counter = Counter()
    callers: Counter = Counter()
    transport_users: Counter = Counter()
    push: dict[str, FileIndex] = {}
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
            push[path] = index
        if path == API_MODULE:
            check_api_module(tree, problems)
    if not (ROOT / API_MODULE).is_file():
        problems.append(f"{API_MODULE}: 缺失")
    check_scrub_module(problems, definitions)
    identity_files = check_identity_files(problems)
    push_files = check_push_code({path: index.tree for path, index in push.items()}, problems, callers)
    delivery_files = check_push_package(push, problems)
    check_codex_command(push.get(CODEX_TRANSPORT), problems)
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
          "不写水位、工具面不开口；"
          f"模板与 CC 传输 {delivery_files} 个文件：投递体只由模板生成、帧只有 type 与 message.content、"
          "显示编号只作显示；Codex 传输：正文只由模板生成，codex queue 命令形状固定、不经 shell、"
          "不带 --resume/--remote")
    return 0


if __name__ == "__main__":
    sys.exit(main())

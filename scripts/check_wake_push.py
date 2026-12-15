#!/usr/bin/env python3
"""I26 - wake push construction gate (syntax-level, tracked and untracked files).

Spec: docs/wake-layer-relocation-design.md, sections 2.3 and 8, as amended
by docs/wake-native-local-design.md, sections 3.8 and 5.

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
      A provider selection can supply the module name at run time. The launcher
      and descriptor handoffs are checked separately, including execve's third
      argument and the common child_env builder.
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
  and plugin/, Unix sockets can only send in the Claude Code transport and
  the verified Codex backend client. The VS Code window reader only receives.
Item 3 - what a push delivers comes from a renderer.
  The pointer renderer takes exactly five inputs and the local renderer takes
  exactly ten. Only the local source's spec may reference the local renderer,
  and only the LAN spec may reference the pointer renderer. text_for() returns
  the renderer selected by the message source's spec.
  In the Claude Code transport the bytes reach the socket only through _write(): every
  .write() call there sits in _write() and writes its unrebound line parameter, the
  socket is opened only there, and every _write() call passes a direct
  frame_bytes(...) call whose argument is a name the same function assigned only
  from text_for(). The frame's message.content uses frame_bytes()'s unrebound
  parameter. In the Codex transport the text item of the command (item 9) is
  a parameter of the function that starts the child, never rebound there; that
  function is only ever called, and every call passes there a name its own
  function assigned only from text_for().
  The Orca command's --text comes directly from orca_pointer(push.codex_wake_id).
  This independent renderer validates its one argument and uses it twice in a
  fixed 214-byte pointer. The shared window and native queue use text_for().
  The CHANNEL renderer gets the target host and wake ID from its source spec
  and returns the Codex pointer before the message body path.
  The pointer template and the two transports never use a name, attribute,
  parameter or keyword called content, sender, metadata, mentions, name,
  base_name or task_id.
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
  The Orca adapter uses one exec site with empty stdin. Only the fixed local
  terminal show, screen read and send commands can reach it, once each and
  outside loops, with ORCA_TIMEOUT_SECONDS bounding each child. Only the Codex
  transport's verified standalone-window branch can call the adapter.
Item 5 - the switch is read first. The two switch defaults are module-level
  boolean literals; the first statement of the entry, and of both observer
  recorders (observe, observe_turn), returns at once when nothing is live; the
  function that calls the transport reads the switch again before the call.
Item 6 - no background, no retry, bounded. The push code imports none of
  threading, sched, multiprocessing, subprocess or concurrent, and holds no
  while loop and no asyncio.sleep; each limit in PUSH_CAPS, including the
  time limits (Claude Code 3 s, Codex queue 20 s, Orca 6 s), is defined exactly once
  as a module-level number literal within its cap, including the local body and
  inactivity limits.
Item 7 - two named write sites. Only the acknowledgement route may call
  ack_inbox(). Only the delivery advancement function reached from turn observation
  may call set_channel_cursor(). Both sites and the call from observe_turn() are required.
  The identity files and the rest of the push code may never name either method,
  the cursor model, the cursor table or the acknowledgement route.
Item 8 - the tool surface stays shut. Nothing under src/aiteam/mcp/ imports a
  push module or names the switch endpoint (settings/wake-push): an agent cannot
  switch waking on through a tool.
Item 11 - source policy lives in the module-level SOURCE_SPECS literal and is
  selected by spec_for(). No other push code may branch on the message source.

Blind spots (left to review and to the subprocess tests that read a launched
API's initial environment): module paths or variable names assembled at
runtime; once a command reaches one checked launch, its other uses through an
attribute, a container or another module are not followed; and a scrubbed dict
repopulated through method calls (env.update(os.environ)). A command string that
reaches no launch at all fails the check rather than slipping through. Items 3, 4
and 9 follow names within one function: text handed over through an attribute, a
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
SERVE_MODULE = "aiteam.runtime.serve"
RESTART_MODULE = "aiteam.runtime.restart_worker"
PROCESS = "src/aiteam/runtime/process.py"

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
    ("scripts/check_session_terminal.py", "_service_handoff",
     'module = {"restart": "aiteam.runtime.restart_worker", "resident": "aiteam.desktop.resident_handoff"}[action]'):
        "AST pattern verifying the service worker allowlist, never executed",
    ("plugin/hooks/session_bootstrap.py", "_local_api_listening.identity", "aiteam.api.app:create_app"):
        "read-only listener identity match for compact/clear grace; starts no API",
    ("src/aiteam/hooks/session_bootstrap.py", "_local_api_listening.identity", "aiteam.api.app:create_app"):
        "read-only listener identity match for compact/clear grace; starts no API",
    ("plugin/hooks/session_bootstrap.py", "_local_api_listening.identity", SERVE_MODULE):
        "read-only listener identity match for the module launcher",
    ("src/aiteam/hooks/session_bootstrap.py", "_local_api_listening.identity", SERVE_MODULE):
        "read-only listener identity match for the module launcher",
    ("src/aiteam/runtime/identity.py", "<module>", "aiteam.api.app:create_app"):
        "legacy listener identity check",
    ("src/aiteam/runtime/identity.py", "is_api_command", SERVE_MODULE):
        "module listener identity check",
    ("src/aiteam/runtime/center.py", "<module>", "aiteam.api.app:create_app"):
        "recognition of a previously registered LaunchAgent",
    ("src/aiteam/runtime/center.py", "<module>", SERVE_MODULE):
        "recognition of the managed launch command",
    ("scripts/install_center_launchd.py", "_draft", SERVE_MODULE):
        "rendering the job definition, not launching the API",
    ("src/aiteam/types.py", "<module>", SERVE_MODULE): "provider metadata default",
    ("src/aiteam/runtime/provider.py", "<module>", SERVE_MODULE): "provider validation",
}
# In-process starts: the enclosing function calls scrub_process_env() before the launch.
IN_PROCESS = {
    ("src/aiteam/runtime/foreground.py", "serve_listener", "aiteam.api.app:create_app"),
}

# argv is selected dynamically or relayed from a descriptor handoff. Match the
# actual process constructor even if no module literal reaches it in this file.
RUNTIME_HANDOFFS = {
    (PROCESS, "spawn", "ServiceProcess"),
    (PROCESS, "handoff_foreground", "run"),
    (PROCESS, "handoff_foreground", "execve"),
    ("scripts/codex_runtime.py", "child_main", "execve"),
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
# The optional editor reader only receives metadata from the installed companion.
EDITOR_READER = "src/aiteam/api/codex_vscode.py"
CODEX_RPC = PUSH_PACKAGE + "codex_rpc.py"
CC_TRANSPORT = PUSH_PACKAGE + "claude_code.py"
CODEX_TRANSPORT = PUSH_PACKAGE + "codex.py"
ORCA_TRANSPORT = PUSH_PACKAGE + "orca.py"
WAKE_PACKAGE = "aiteam.api.wake_push"
ORCA_MODULE = WAKE_PACKAGE + ".orca"
SOCKET_HOME = CC_TRANSPORT
KEY_FILE_OUTSIDE_PUSH = "src/aiteam/api/session_registry.py"

# Items 3, 4 and 11: the renderers, source lookup and Claude Code transport.
TEMPLATE_FILE = PUSH_PACKAGE + "template.py"
TEMPLATE_FUNCTION = "render"
TEMPLATE_PARAMS = ("channel", "unread", "from_host", "number", "language")
LOCAL_TEMPLATE_FUNCTION = "render_local"
LOCAL_TEMPLATE_PARAMS = ("channel", "mention", "sender", "from_host", "content", "target_host", "language",
                         "codex_wake_id", "project_id", "reply_to")
TEXT_FUNCTION = "text_for"
ORCA_POINTER = "orca_pointer"
ORCA_POINTER_TEXT = r"""(
    f'[AI Team OS channel] channel_read(channel, wake_id="{wake_id}") then '
    f'channel_read_ack(channel, reader_name, created_at, project_id).\n[AI Team OS wake {wake_id}]'
)"""
SPECS_FILE = PUSH_PACKAGE + "specs.py"
SPECS_NAME = "SOURCE_SPECS"
SPEC_LOOKUP = "spec_for"
SOURCE_KEYS = frozenset({"CHANNEL", "LAN"})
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
ORCA_TIMEOUT = "ORCA_TIMEOUT_SECONDS"
PUSH_CAPS = {
    "WRITE_BUDGET_S": 3,  # Claude Code transport: connect plus write (design: 2)
    "QUEUE_TIMEOUT_SECONDS": 20,  # Codex transport: one codex queue (design: 15)
    "FANOUT_CAP": 4,  # sessions one message pushes to
    "MERGE_MINUTES": 60,  # an unread push holds the next one this long (design: 30)
    ORCA_TIMEOUT: 6,  # Orca transport: one local CLI call
}
BODY_CAP = "BODY_MAX_CHARS"
SILENCE_CAP = "CODEX_SILENCE_SECONDS"
SILENCE_FILES = {"src/aiteam/types.py", "src/aiteam/api/session_presence.py"}
LOCAL_CAPS = {BODY_CAP: 16_000, SILENCE_CAP: 30 * 60}

# Item 8: the tool surface never reaches the push code or its switch endpoint.
MCP_PACKAGE = "src/aiteam/mcp/"
PUSH_MODULES = ("aiteam.api.wake_push", "aiteam.storage.wake_push")
SWITCH_ROUTE_TEXT = "settings/wake-push"

# Item 7, identity part: the channel identity code, file by file. A missing file fails,
# so renaming one cannot quietly take it out of the check.
IDENTITY_FILES = (
    "src/aiteam/storage/channel_identities.py",
    "src/aiteam/api/channel_identity.py",
    "src/aiteam/api/channel_recipients.py",
    "src/aiteam/services/notices/_identity_note_text.py",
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
ORCA_COMMAND_FLAGS = {
    "show": "",
    "read": ', "--screen", "--limit", "6"',
    "send": ', "--text", text, "--enter", "--wait-submit", "2"',
}
ORCA_CALL_GUARDS = (
    "view", 'view.launch_source == "orca"', 'view.mode == "standalone"',
    "push.codex_wake_id", "target.receipt_id == push.codex_wake_id",
    "writer", "view.orca_pane", 'writer.kind == "standalone"', "writer.window_unambiguous",
    "view.pid == writer.pid", "view.process_start_token == writer.process_start_token",
)
CURSOR_ACK_SITE = ("src/aiteam/api/routes/channels.py", "advance_channel_cursor")
CURSOR_TURN_SITE = (PUSH_OBSERVER_FILE, "_advance_delivered_cursor")
CURSOR_SITES = {"ack_inbox": CURSOR_ACK_SITE, "set_channel_cursor": CURSOR_TURN_SITE}
WATERMARK_WRITERS = frozenset({*CURSOR_SITES, "ChannelReadCursorModel"})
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


def _matches_expression(node: ast.AST | None, source: str) -> bool:
    """Compare syntax without requiring the checked source's formatting."""
    return node is not None and ast.dump(node) == ast.dump(ast.parse(source, mode="eval").body)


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

    def ancestors(self, node: ast.AST):
        """Yield each node and its parent, out to the module."""
        while (parent := self.parent.get(id(node))) is not None:
            yield node, parent
            node = parent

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
            if _called_name(parent) in LAUNCHERS or _called_name(parent) in {"ServiceProcess", "Config"}:
                return [parent]
            node = parent
            continue
        if isinstance(parent, CONTAINERS) or (
            isinstance(parent, ast.Subscript) and node is parent.value and isinstance(node, ast.Dict)
        ):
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
    if _called_name(call) == "execve" and len(call.args) == 3:
        value = call.args[2]

    def clean(expr: ast.expr | None) -> bool:
        if _is_scrub_call(expr):
            return True
        if not isinstance(expr, ast.Call):
            return False
        if index.path == PROCESS:
            return isinstance(expr.func, ast.Name) and expr.func.id == "child_env"
        return (index.path in {"src/aiteam/runtime/restart.py", "src/aiteam/runtime/restart_worker.py"}
                and isinstance(expr.func, ast.Attribute) and expr.func.attr == "child_env"
                and isinstance(expr.func.value, ast.Name) and expr.func.value.id == "process")

    if clean(value):
        return True
    if not isinstance(value, ast.Name):
        return False
    scope = index.scope.get(id(call), index.tree)
    bindings = index.bindings(value.id, scope)
    return bool(bindings) and all(
        isinstance(b, (ast.Assign, ast.AnnAssign)) and clean(b.value) for b in bindings
    )


def _scrubs_before(index: FileIndex, call: ast.Call) -> bool:
    scope = index.scope.get(id(call), index.tree)
    return any(
        isinstance(node, ast.Call) and _called_name(node) == SELF_SCRUB_CALL and node.lineno < call.lineno
        for node in index.walk_scope(scope)
    )


def _runtime_launches(index: FileIndex, problems: list[str], seen_sites: Counter) -> set[int]:
    """Check the shared environment builder and each dynamically selected launch."""
    checked: set[int] = set()
    for node in ast.walk(index.tree):
        if index.path == PROCESS and isinstance(node, ast.FunctionDef) and node.name == "child_env":
            seen_sites[PROCESS, "child_env", SCRUB_CALL] += 1
            returns = [part.value for part in index.walk_scope(node) if isinstance(part, ast.Return)]
            names = index.bindings("env", node)
            if (not returns or not all(isinstance(ret, ast.Name) and ret.id == "env" for ret in returns)
                    or len(names) != 1 or not isinstance(names[0], ast.Assign) or not _is_scrub_call(names[0].value)):
                problems.append(f"{index.path}:{node.lineno}: child_env 没有返回由 scrub_session_env() 创建的环境")
        if not isinstance(node, ast.Call):
            continue
        site = (index.path, index.scope_name(node), _called_name(node))
        if site not in RUNTIME_HANDOFFS:
            continue
        seen_sites[site] += 1
        checked.add(id(node))
        if not _env_from_scrub(index, node):
            problems.append(f"{index.path}:{node.lineno}: {site[2]}() 没有带 env=scrub_session_env(...)")
    return checked


def check_launches(index: FileIndex, docstrings: set[int], problems: list[str], seen_sites: Counter) -> int:
    """(a): every string naming the API module reaches a checked launch or is registered."""
    checked = _runtime_launches(index, problems, seen_sites)
    for node in ast.walk(index.tree):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and any(name in node.value for name in (API_DOTTED, SERVE_MODULE, RESTART_MODULE))
                and id(node) not in docstrings):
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


def _check_editor_reader(index: FileIndex, problems: list[str]) -> None:
    """Pin the one metadata reader and reject a second channel for sending."""
    required = {"socket": "_read_endpoint", "connect": "_read_endpoint",
                "_peer_pid": "_read_endpoint", "recv": "_read_snapshot"}
    counts = Counter()
    forbidden = {"send", "sendmsg", "sendto", "sendall", "sendfile", "write", "writelines",
                 "makefile", "fileno", "detach", "connect_ex", "listen", "accept", "bind"}
    for node in ast.walk(index.tree):
        if isinstance(node, ast.Attribute) and node.attr in forbidden:
            problems.append(f"{index.path}:{node.lineno}: VS Code 窗口读取器只读，禁止 {node.attr}")
        if isinstance(node, ast.Call) and (name := _called_name(node)) in required:
            counts[name] += 1
            if index.scope_name(node) != required[name]:
                problems.append(f"{index.path}:{node.lineno}: VS Code 窗口读取器的 {name} 位置变动")
    if any(counts[name] != 1 for name in required):
        problems.append(f"{index.path}: VS Code 窗口读取器须唯一连接、核对对端进程并只接收快照")


def _check_codex_rpc(index: FileIndex, problems: list[str]) -> None:
    """One local socket. Check its peer before the handshake and ownership on each send."""
    required = {
        "connect": ["_require_owner", "socket", "sock_connect", "_is_owned_peer", "_require_owner", "unix_connect"],
        "CodexRpc._send": ["_require_owner", "send"],
    }
    tracked = {name for names in required.values() for name in names}
    observed: dict[str, list[str]] = {}
    calls = sorted((node for node in ast.walk(index.tree) if isinstance(node, ast.Call)), key=lambda n: n.lineno)
    for call in calls:
        name = _called_name(call)
        if name in tracked:
            observed.setdefault(index.scope_name(call), []).append(name)
        if name == "unix_connect":
            args = {arg.arg: arg.value for arg in call.keywords}
            peer = args.get("sock")
            if call.args or "path" in args or None in args or not isinstance(peer, ast.Name) or peer.id != "peer":
                problems.append(f"{index.path}:{call.lineno}: Codex 共享后端必须复用已核实的连接")
    if observed != required:
        problems.append(f"{index.path}: Codex 共享后端须唯一连接、核对对端进程并在每次发送前复核归属")


def check_python_file(index: FileIndex, problems: list[str]) -> None:
    """(d), (e) and the unix socket part of item 1 for one parsed file."""
    key_file = _is_push_file(index.path) or index.path == KEY_FILE_OUTSIDE_PUSH
    if index.path == EDITOR_READER:
        _check_editor_reader(index, problems)
    if index.path == CODEX_RPC:
        _check_codex_rpc(index, problems)
    for node in ast.walk(index.tree):
        if (isinstance(node, (ast.Import, ast.ImportFrom)) and _imports_orca(index, node)
                and (index.path != CODEX_TRANSPORT or node is not _wake_package_import(index, "orca", index.tree))):
            problems.append(f"{index.path}:{node.lineno}: Orca 传输只许由 {CODEX_TRANSPORT} 导入")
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
                if (index.path == CODEX_RPC and hit == "AF_UNIX"
                        and isinstance(node, ast.Attribute) and index.scope_name(node) == "connect"):
                    continue
                if index.path == EDITOR_READER:
                    if (hit == "AF_UNIX" and isinstance(node, ast.Attribute)
                            and index.scope_name(node) == "_read_endpoint"):
                        continue
                    problems.append(f"{index.path}:{node.lineno}: VS Code 窗口读取器不允许额外的 {hit}")
                    continue
                problems.append(f"{index.path}:{node.lineno}: 用了 {hit}；unix socket 只许出现在 {SOCKET_HOME}、"
                                "Codex 共享后端受检入口及 VS Code 只读快照")


def _imports_orca(index: FileIndex, node: ast.Import | ast.ImportFrom) -> bool:
    """Imports that can call the adapter. Receipt presentation only needs its enum."""
    if isinstance(node, ast.Import):
        return any(alias.name == ORCA_MODULE for alias in node.names)
    module = node.module
    if node.level:
        package = index.path.split("/")[1:-1]
        if node.level > len(package):
            return False
        module = ".".join([*package[:len(package) - node.level + 1], module or ""]).rstrip(".")
    if module == ORCA_MODULE:
        return any(alias.name != "QueueFallback" for alias in node.names)
    return module == WAKE_PACKAGE and any(alias.name == "orca" for alias in node.names)


def _wake_package_import(index: FileIndex, name: str, scope: ast.AST) -> ast.ImportFrom | None:
    bindings = index.bindings(name, scope)
    if len(bindings) != 1 or not isinstance(bindings[0], ast.ImportFrom):
        return None
    imported = bindings[0]
    if (imported in index.tree.body and (imported.level, imported.module) in {(0, WAKE_PACKAGE), (1, None)}
            and any(alias.name == name and alias.asname in (None, name) for alias in imported.names)):
        return imported
    return None


def _parse(path: str, problems: list[str], item: str) -> ast.Module | None:
    """The parsed file, or None with a problem said (a missing file is the caller's to judge)."""
    try:
        return ast.parse((ROOT / path).read_text(encoding="utf-8"), filename=path)
    except FileNotFoundError:
        return None
    except (OSError, SyntaxError, UnicodeError) as exc:
        problems.append(f"{path}: 无法解析（{type(exc).__name__}），I26 {item} 看不见它")
        return None


def _watermark_hits(path: str, tree: ast.Module, problems: list[str], why: str, *,
                    exempt: frozenset[int] = frozenset(), writer_only: bool = False) -> None:
    """Item 7: flag references to the read-watermark writer, table or route."""
    prohibited = set(CURSOR_SITES) if writer_only else WATERMARK_WRITERS | set(WATERMARK_TEXTS)
    for node in ast.walk(tree):
        if id(node) in exempt:
            continue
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
        for hit in sorted(prohibited.intersection(names)):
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
                            "不写已读水位（水位键是被点名的名字）")
    return len(IDENTITY_FILES)


def check_cursor_calls(index: FileIndex, problems: list[str], calls: Counter) -> None:
    """Item 7: count direct cursor writes and reserve the observer's write for turn handling."""
    exempt = set()
    for node in ast.walk(index.tree):
        if not isinstance(node, ast.Call) or (writer := _called_name(node)) not in CURSOR_SITES:
            continue
        site = (index.path, index.scope_name(node))
        if site == CURSOR_SITES[writer]:
            calls[site] += 1
            exempt.add(id(node.func))
        else:
            problems.append(f"{index.path}:{node.lineno}: {site[1]} 不在 {writer} 的登记调用点内")
    push_file = _is_push_file(index.path)
    _watermark_hits(index.path, index.tree, problems,
                    "推送代码不写已读水位（回合观测的送达推进除外）" if push_file else "水位只从登记调用点推进",
                    exempt=frozenset(exempt), writer_only=not push_file)
    turn_ref = CURSOR_TURN_SITE[1]
    for node in _references(index, turn_ref):
        parent = index.parent[id(node)]
        if (index.path == PUSH_OBSERVER_FILE and index.scope_name(node) == "observe_turn"
                and isinstance(parent, ast.Call) and parent.func is node):
            calls[PUSH_OBSERVER_FILE, "observe_turn"] += 1
        else:
            problems.append(f"{index.path}:{node.lineno}: {turn_ref} 只许由 observe_turn() 直接调用")


def _check_cursor_counts(calls: Counter, problems: list[str]) -> None:
    for path, fn in (CURSOR_ACK_SITE, CURSOR_TURN_SITE, (PUSH_OBSERVER_FILE, "observe_turn")):
        if calls[path, fn] != 1:
            problems.append(f"{path} {fn}: 命中 {calls[path, fn]} 处水位推进调用，应恰好 1 处")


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


def _check_caps(index: FileIndex, caps: dict[str, int], problems: list[str], defined: Counter) -> None:
    """Item 6: each module-level limit is a number literal within its cap."""
    for name, cap in caps.items():
        for binding in index.bindings(name, index.tree):
            if isinstance(binding, (ast.Import, ast.ImportFrom)):
                continue
            if not isinstance(binding, (ast.Assign, ast.AnnAssign)) or binding not in index.tree.body:
                problems.append(f"{index.path}:{binding.lineno}: {name} 须是模块级数字字面量")
                continue
            defined[name] += 1
            value = binding.value
            if not _is_number(value):
                problems.append(f"{index.path}:{binding.lineno}: {name} 不是数字字面量；上限只能写成字面量")
            elif not 0 < value.value <= cap:
                problems.append(f"{index.path}:{binding.lineno}: {name} = {value.value}，应在 (0, {cap}] 之内")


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


def check_push_caps(indexes: list[FileIndex], problems: list[str]) -> None:
    """Require each cap once, including the timeout shared with storage."""
    defined: Counter = Counter()
    push_caps = PUSH_CAPS | LOCAL_CAPS
    for index in indexes:
        caps = {SILENCE_CAP: LOCAL_CAPS[SILENCE_CAP]} if index.path in SILENCE_FILES else push_caps
        _check_caps(index, caps, problems, defined)
    for name in sorted(push_caps):
        if defined[name] != 1:
            problems.append(f"唤醒代码里 {name} 定义了 {defined[name]} 次，应恰好 1 次（模块级数字字面量）")


def check_push_code(push: dict[str, FileIndex], problems: list[str], callers: Counter) -> int:
    """Items 1, 5 and 6 over the push code; returns how many files it checked."""
    trees = {path: index.tree for path, index in push.items()}
    _check_entry_sites(trees, problems, callers)
    deliveries: list[tuple[str, ast.Call]] = []
    for path, index in sorted(push.items()):
        for node in ast.walk(index.tree):
            if ((isinstance(node, ast.Name) and node.id == "TAKEOVER_WINDOW_HOURS")
                    or (isinstance(node, ast.Attribute)
                        and node.attr in {"latest_sender", "recent_senders", "record_sent"})):
                problems.append(f"{path}:{node.lineno}: 不许按最近发件人选择点名目标")
            for hit in _background_hits(node):
                problems.append(f"{path}:{node.lineno}: 用了 {hit}；推送代码不起后台、不轮询、不重试")
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and _called_name(node) == TRANSPORT_CALL):
                deliveries.append((path, node))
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


def _references(index: FileIndex, name: str, *, scope: ast.AST | None = None) -> list[ast.AST]:
    """Loads of ``name`` as a bare name or an attribute."""
    return [node for node in ast.walk(scope or index.tree)
            if (isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Load))
            or (isinstance(node, ast.Attribute) and node.attr == name and isinstance(node.ctx, ast.Load))]


def _is_call_of(node: ast.AST | None, name: str) -> bool:
    if isinstance(node, ast.Await):
        node = node.value
    return isinstance(node, ast.Call) and _called_name(node) == name


def _bound_values(index: FileIndex, name: ast.Name) -> list[ast.expr | None]:
    """The assigned values of a name whose bindings all use simple assignment."""
    function = _enclosing_function(index, name)
    if function is None:
        return []
    values = []
    for binding in index.bindings(name.id, function):
        if (index.scope[id(binding)] is not function or not isinstance(binding, (ast.Assign, ast.AnnAssign))
                or isinstance(binding, ast.Assign) and any(not isinstance(t, ast.Name) for t in binding.targets)):
            return []
        values.append(binding.value)
    return values


def _all_bound_from(index: FileIndex, name: ast.Name, producer: str) -> bool:
    """Whether every binding assigns a direct (awaited) ``producer(...)`` call."""
    values = _bound_values(index, name)
    return bool(values) and all(_is_call_of(value, producer) for value in values)


def _bound_to_expression(index: FileIndex, node: ast.AST, source: str) -> bool:
    values = _bound_values(index, node) if isinstance(node, ast.Name) else []
    return bool(values) and all(_matches_expression(value, source) for value in values)


def _check_renderer_signature(
    index: FileIndex, render: ast.FunctionDef | ast.AsyncFunctionDef, expected: tuple[str, ...],
    problems: list[str],
) -> None:
    args = render.args
    params = tuple(a.arg for a in args.posonlyargs + args.args)
    if params != expected or args.vararg or args.kwarg or args.kwonlyargs:
        problems.append(f"{index.path}:{render.lineno}: {render.name}() 的形参须恰为 "
                        f"{', '.join(expected)}，现为 {params}")


def _module_literal(index: FileIndex, name: str) -> ast.expr | None:
    bindings = index.bindings(name, index.tree)
    if len(bindings) != 1 or bindings[0] not in index.tree.body:
        return None
    binding = bindings[0]
    if isinstance(binding, ast.AnnAssign):
        return binding.value
    if isinstance(binding, ast.Assign) and len(binding.targets) == 1 and isinstance(binding.targets[0], ast.Name):
        return binding.value
    return None


def _source_key(node: ast.AST | None) -> str | None:
    if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
            and node.value.id == "WakeSource" and node.attr in SOURCE_KEYS):
        return node.attr
    return None


def _check_spec_table(specs: FileIndex, problems: list[str]) -> dict[str, ast.Call]:
    table = _module_literal(specs, SPECS_NAME)
    if not isinstance(table, ast.Dict):
        problems.append(f"{specs.path}: {SPECS_NAME} 须恰有一个模块级字典字面量定义")
        return {}
    keys = [_source_key(key) for key in table.keys]
    if len(keys) != len(SOURCE_KEYS) or set(keys) != SOURCE_KEYS:
        problems.append(f"{specs.path}:{table.lineno}: {SPECS_NAME} 须恰有 CHANNEL、LAN 各一行")
        return {}
    rows = {}
    for key, value in zip(keys, table.values, strict=True):
        if not isinstance(value, ast.Call) or _called_name(value) != "SourceSpec":
            problems.append(f"{specs.path}:{value.lineno}: {SPECS_NAME} 的 {key} 行须直接构造 SourceSpec")
            continue
        rows[key] = value
    return rows


def _check_spec_lookup(specs: FileIndex, problems: list[str]) -> None:
    lookup = _function(specs, SPEC_LOOKUP)
    refs = _references(specs, SPECS_NAME)
    if lookup is not None and len(refs) == 1:
        args = lookup.args
        formals = args.posonlyargs + args.args
        body = _body(lookup)
        if (len(formals) == 1 and not (args.vararg or args.kwarg or args.kwonlyargs or args.defaults)
                and len(body) == 1 and isinstance(body[0], ast.Return)):
            value = body[0].value
            if (isinstance(value, ast.Subscript) and value.value is refs[0]
                    and isinstance(value.slice, ast.Name) and value.slice.id == formals[0].arg
                    and isinstance(value.ctx, ast.Load)):
                return
    problems.append(f"{specs.path}: {SPEC_LOOKUP}() 须直接从 {SPECS_NAME} 按唯一入参取规格，"
                    "规格表只在此处读取")


def _is_source_value(index: FileIndex, value: ast.AST, seen: set[int]) -> bool:
    """Follow a source field or enum through scalar aliases and .value in the same file."""
    if id(value) in seen:
        return False
    seen.add(id(value))
    if isinstance(value, ast.Attribute):
        return (value.attr == "source" or _source_key(value) is not None
                or (value.attr == "value" and _is_source_value(index, value.value, seen)))
    if isinstance(value, ast.BoolOp):
        return any(_is_source_value(index, operand, seen) for operand in value.values)
    if isinstance(value, ast.UnaryOp) and isinstance(value.op, ast.Not):
        return _is_source_value(index, value.operand, seen)
    if not isinstance(value, ast.Name):
        return False
    bindings = index.bindings(value.id, index.scope[id(value)])
    return any(
        (isinstance(binding, ast.arg) and isinstance(binding.annotation, ast.Name)
         and binding.annotation.id == "WakeSource")
        or (isinstance(binding, (ast.Assign, ast.AnnAssign)) and binding.value is not None
            and _is_source_value(index, binding.value, seen))
        for binding in bindings
    )


def _check_source_branches(index: FileIndex, problems: list[str]) -> None:
    for node in ast.walk(index.tree):
        if isinstance(node, ast.Compare):
            operands = (node.left, *node.comparators)
        elif isinstance(node, ast.Match):
            operands = (node.subject,)
        elif isinstance(node, (ast.If, ast.IfExp, ast.While, ast.Assert)):
            operands = (node.test,)
        else:
            continue
        if any(_is_source_value(index, operand, set()) for operand in operands):
            problems.append(f"{index.path}:{node.lineno}: 不许按来源分支；用 {SPEC_LOOKUP}() 取得来源规格")


def _check_source_specs(push: dict[str, FileIndex], problems: list[str]) -> dict[str, ast.Call]:
    specs = push.get(SPECS_FILE)
    if specs is None:
        problems.append(f"{SPECS_FILE}: 缺失（{SPECS_NAME} 是 I26 ⑪ 的锚点）")
        return {}
    rows = _check_spec_table(specs, problems)
    _check_spec_lookup(specs, problems)
    for index in push.values():
        _check_source_branches(index, problems)
        bypass = any(isinstance(node, ast.ImportFrom) and any(alias.name == SPECS_NAME for alias in node.names)
                     for node in ast.walk(index.tree))
        if index is not specs and (bypass or _references(index, SPECS_NAME)):
            problems.append(f"{index.path}: 只许用 {SPEC_LOOKUP}() 读取 {SPECS_NAME}")
    return rows


def _check_renderer_returns(template: FileIndex, problems: list[str]) -> None:
    text_for = _function(template, TEXT_FUNCTION)
    if text_for is None:
        problems.append(f"{TEMPLATE_FILE}: 缺少 {TEXT_FUNCTION}()（两个传输取投递正文的唯一入口）")
        return
    returned = [node.value for node in template.walk_scope(text_for) if isinstance(node, ast.Return)]
    if not returned or not all(_is_spec_renderer_call(template, value) for value in returned):
        problems.append(f"{TEMPLATE_FILE}: {TEXT_FUNCTION}() 只许返回由来源规格选定的渲染函数的结果")


def _is_spec_renderer_call(index: FileIndex, value: ast.expr | None) -> bool:
    if not isinstance(value, ast.Call) or not isinstance(value.func, ast.Attribute) or value.func.attr != "renderer":
        return False
    spec = value.func.value
    specs = _bound_values(index, spec) if isinstance(spec, ast.Name) else [spec]
    return (bool(specs) and all(_is_message_spec_lookup(spec) for spec in specs)
            and not value.keywords and len(value.args) == 1 and isinstance(value.args[0], ast.Starred)
            and _matches_expression(value.args[0].value, f"{ast.unparse(spec)}.render_args(target, push, language)"))


def _is_message_spec_lookup(spec: ast.expr | None) -> bool:
    if not isinstance(spec, ast.Call) or _called_name(spec) != SPEC_LOOKUP or len(spec.args) != 1 or spec.keywords:
        return False
    source = spec.args[0]
    return (isinstance(source, ast.Attribute) and source.attr == "source"
            and isinstance(source.value, ast.Name) and source.value.id == "push")


def _check_renderer_registration(
    push: dict[str, FileIndex], rows: dict[str, ast.Call], source: str, name: str,
    problems: list[str],
) -> None:
    row = rows.get(source)
    refs = [(index, node) for index in push.values() for node in _references(index, name)]
    registrations = [] if row is None else [kw.value for kw in row.keywords if kw.arg == "renderer"]
    specs = push.get(SPECS_FILE)
    registration_import = _renderer_import(specs, name) if specs is not None else None
    if (len(refs) != 1 or len(registrations) != 1 or refs[0][0].path != SPECS_FILE
            or refs[0][1] is not registrations[0] or not isinstance(registrations[0], ast.Name)
            or registration_import is None):
        problems.append(f"{SPECS_FILE}: {name} 只许从模板模块导入，在 {SPECS_NAME} 的 {source} 行登记为 renderer")
    for index in push.values():
        for node in ast.walk(index.tree):
            if (node is not registration_import and isinstance(node, ast.ImportFrom)
                    and any(alias.name == name for alias in node.names)):
                problems.append(f"{index.path}:{node.lineno}: {name} 只许在 {SPECS_FILE} 导入供规格登记")


def _renderer_import(specs: FileIndex, name: str) -> ast.ImportFrom | None:
    bindings = specs.bindings(name, specs.tree)
    if len(bindings) != 1 or not isinstance(bindings[0], ast.ImportFrom):
        return None
    imported = bindings[0]
    declarations = [alias for alias in imported.names if alias.name == name]
    if (imported in specs.tree.body
            and (imported.level, imported.module) in {(0, "aiteam.api.wake_push.template"), (1, "template")}
            and len(declarations) == 1 and declarations[0].asname in (None, name)):
        return imported
    return None


def _check_renderer_definition(
    template: FileIndex, name: str, params: tuple[str, ...], problems: list[str],
) -> ast.FunctionDef | None:
    definitions = [node for node in template.tree.body
                   if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name]
    if (len(definitions) != 1 or not isinstance(definitions[0], ast.FunctionDef)
            or template.bindings(name, template.tree)):
        problems.append(f"{template.path}: {name}() 须恰有一个模块级定义（I26 ③ 的同步渲染函数）")
        return None
    render = definitions[0]
    _check_renderer_signature(template, render, params, problems)
    return render


def _check_codex_pointer(template: FileIndex, local: ast.FunctionDef, problems: list[str]) -> None:
    """A receipt-bearing Codex reminder returns before the full-message path."""
    pointer = _check_renderer_definition(
        template, "_codex_pointer", ("channel", "wake_id", "mention", "project_id", "language"), problems,
    )
    if pointer is not None:
        _check_others_text(template, problems, scope=pointer)
    predicate = "target_host == HarnessId.CODEX and codex_wake_id is not None"
    render = "_codex_pointer(channel, codex_wake_id, mention, project_id, language)"
    inputs = ("channel", "target_host", "codex_wake_id", "mention", "project_id", "language")
    for statement in local.body:
        if (isinstance(statement, ast.If) and _matches_expression(statement.test, predicate)
                and len(statement.body) == 1 and isinstance(statement.body[0], ast.Return)
                and _matches_expression(statement.body[0].value, render)
                and all(_unrebound_parameter(template, local, name) for name in inputs)):
            return
        if any(isinstance(node, ast.Return) for node in ast.walk(statement)):
            break
    problems.append(f"{template.path}:{local.lineno}: 带唤醒 ID 的 Codex 须直接返回 Codex 指针，先于正文路径")


def _check_orca_pointer(template: FileIndex, problems: list[str]) -> None:
    pointer = _check_renderer_definition(template, ORCA_POINTER, ("wake_id",), problems)
    if pointer is None:
        return
    _check_others_text(template, problems, scope=pointer)
    body = _body(pointer)
    guard = body[0] if body else None
    pattern = r're.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")'
    if (not isinstance(guard, ast.If) or guard.orelse or len(guard.body) != 1
            or not _matches_expression(guard.test, "not isinstance(wake_id, str) or not _WAKE_ID.fullmatch(wake_id)")
            or not isinstance(guard.body[0], ast.Raise) or guard.body[0].cause is not None
            or not _matches_expression(guard.body[0].exc, 'TemplateInvalidError("codex_wake_id")')
            or not _matches_expression(_module_literal(template, "_WAKE_ID"), pattern)):
        problems.append(f"{template.path}:{pointer.lineno}: {ORCA_POINTER}() 须先验证原生唤醒 ID")
    if (len(body) != 2 or not isinstance(body[1], ast.Return)
            or not _matches_expression(body[1].value, ORCA_POINTER_TEXT)):
        problems.append(f"{template.path}:{pointer.lineno}: {ORCA_POINTER}() 须返回固定的 214 字节短指针")


def _check_pointer_source(specs: FileIndex, channel: ast.Call, problems: list[str]) -> None:
    args_fn = _function(specs, "_local_args")
    args = [kw.value for kw in channel.keywords if kw.arg == "render_args"]
    body = _body(args_fn) if args_fn is not None else []
    if (args_fn is not None and len(args) == 1 and _matches_expression(args[0], "_local_args") and len(body) == 1
            and isinstance(body[0], ast.Return) and isinstance(body[0].value, ast.Tuple)):
        _check_renderer_signature(specs, args_fn, ("target", "push", "language"), problems)
        values = body[0].value.elts
        if (len(values) == len(LOCAL_TEMPLATE_PARAMS)
                and _matches_expression(values[LOCAL_TEMPLATE_PARAMS.index("target_host")], "target.harness")
                and _matches_expression(values[LOCAL_TEMPLATE_PARAMS.index("codex_wake_id")], "push.codex_wake_id")):
            return
    problems.append(f"{specs.path}: CHANNEL 规格须向渲染函数的相应形参传入 target.harness 与 push.codex_wake_id")


def check_push_package(push: dict[str, FileIndex], problems: list[str]) -> int:
    """Items 3 and 11 across the push package; item 4 in the Claude Code transport."""
    rows = _check_source_specs(push, problems)
    _check_renderer_registration(push, rows, "CHANNEL", LOCAL_TEMPLATE_FUNCTION, problems)
    _check_renderer_registration(push, rows, "LAN", TEMPLATE_FUNCTION, problems)
    if "CHANNEL" in rows:
        _check_pointer_source(push[SPECS_FILE], rows["CHANNEL"], problems)
    template = push.get(TEMPLATE_FILE)
    if template is None:
        problems.append(f"{TEMPLATE_FILE}: 缺失（指针模板的唯一出处，I26 ③）")
        return 0
    pointer = _check_renderer_definition(template, TEMPLATE_FUNCTION, TEMPLATE_PARAMS, problems)
    if pointer is not None:
        _check_others_text(template, problems, scope=pointer)
    _check_orca_pointer(template, problems)
    local = _check_renderer_definition(template, LOCAL_TEMPLATE_FUNCTION, LOCAL_TEMPLATE_PARAMS, problems)
    if local is not None:
        if not _references(template, BODY_CAP, scope=local):
            problems.append(f"{template.path}: {LOCAL_TEMPLATE_FUNCTION}() 须使用正文上限 {BODY_CAP}")
        _check_codex_pointer(template, local, problems)
    _check_renderer_returns(template, problems)
    for path in (CC_TRANSPORT, CODEX_TRANSPORT, ORCA_TRANSPORT):
        if path in push:
            _check_others_text(push[path], problems)
    transport = push.get(CC_TRANSPORT)
    if transport is None:
        problems.append(f"{CC_TRANSPORT}: 缺失（Claude Code 传输，I26 ③ ④ 的锚点）")
        return 1
    _check_cc_body(transport, problems)
    _check_cc_frame(transport, problems)
    return 2


def _check_others_text(index: FileIndex, problems: list[str], *, scope: ast.AST | None = None) -> None:
    """Item 3: no name of what someone else wrote appears in the template or a transport."""
    for node in ast.walk(scope or index.tree):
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
    if not _unrebound_parameter(index, write, frame_param):
        problems.append(f"{CC_TRANSPORT}:{write.lineno}: {CC_WRITE}() 的 {frame_param} 形参不得重新赋值")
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
    frame_builder = _function(index, CC_FRAME)
    if len(outer) == 1 and len(frames) == 2 and frame_builder is not None:
        frame = outer[0]
        keys = [k.value if isinstance(k, ast.Constant) else None for k in frame.keys]
        message = dict(zip(keys, frame.values)).get("message")
        if (sorted(map(str, keys)) == ["message", "type"] and isinstance(message, ast.Dict)
                and len(message.keys) == 1 and isinstance(message.keys[0], ast.Constant)
                and message.keys[0].value == "content" and _enclosing_function(index, frame) is frame_builder):
            text = message.values[0]
            params = frame_builder.args.posonlyargs + frame_builder.args.args
            if not (len(params) == 1 and isinstance(text, ast.Name) and text.id == params[0].arg
                    and _unrebound_parameter(index, frame_builder, text.id)):
                problems.append(f"{CC_TRANSPORT}:{text.lineno}: 帧中 message.content 须直接使用 "
                                f"{CC_FRAME}() 的原始形参")
            return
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


def _unrebound_parameter(index: FileIndex, function: ast.AST, name: str) -> bool:
    bindings = index.bindings(name, function)
    return len(bindings) == 1 and isinstance(bindings[0], ast.arg)


def _check_codex_text(index: FileIndex, launch: ast.Call, argv: ast.List, problems: list[str]) -> None:
    """Item 3, Codex half: the command's text is a parameter fed only from text_for() by every caller."""
    launcher, text = _enclosing_function(index, launch), argv.elts[-1]
    params = [a.arg for a in launcher.args.posonlyargs + launcher.args.args] if launcher is not None else []
    if not (isinstance(text, ast.Name) and text.id in params and _unrebound_parameter(index, launcher, text.id)):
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
        if given is None or not _bound_to_expression(index, given, "await template.text_for(target, push)"):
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
    _check_transport_timeout(codex, CODEX_TIMEOUT, problems)
    shared = [node for node in ast.walk(codex.tree)
              if isinstance(node, ast.Call) and _matches_expression(node.func, "codex_protocol.submit")]
    if (len(shared) != 1 or len(shared[0].args) < 3
            or not _bound_to_expression(codex, shared[0].args[2], "await template.text_for(target, push)")):
        problems.append(f"{codex.path}: Codex 共享窗口须使用 template.text_for(target, push) 渲染的文本")


def _check_transport_timeout(
    index: FileIndex, limit: str, problems: list[str], *, scope: ast.AST | None = None,
) -> None:
    """Item 9: the timeout takes the transport file's own bounded literal."""
    uses = [arg for node in ast.walk(scope or index.tree)
            if isinstance(node, ast.Call) and _called_name(node) == "timeout"
            for arg in node.args if isinstance(arg, ast.Name) and arg.id == limit]
    if not uses:
        problems.append(f"{index.path}: 没有 asyncio.timeout({limit}) 限住子进程")
    cap = PUSH_CAPS[limit]
    for use in uses:
        bindings = index.bindings(limit, index.scope.get(id(use), index.tree))
        binding = bindings[0] if len(bindings) == 1 else None
        literal = (isinstance(binding, ast.Assign) and index.scope.get(id(binding)) is index.tree
                   and _is_number(binding.value) and 0 < binding.value.value <= cap)
        if not literal:
            problems.append(f"{index.path}:{use.lineno}: asyncio.timeout() 用的 {limit} 须是本文件模块级"
                            f"只赋值一次的数字字面量，在 (0, {cap}] 之内（不是别处的定义或函数里的同名变量）")


def _check_orca_exec(orca: FileIndex, runner: ast.AST, problems: list[str]) -> None:
    """Only the checked argv reaches the child, and stdin stays empty."""
    launches = [node for node in ast.walk(orca.tree)
                if isinstance(node, ast.Call) and _called_name(node) in LAUNCHERS]
    for node in ast.walk(orca.tree):
        if isinstance(node, ast.keyword) and node.arg == "shell":
            problems.append(f"{orca.path}:{node.value.lineno}: 出现 shell= 参数；Orca 命令不经 shell")
    if (len(launches) != 1 or _enclosing_function(orca, launches[0]) is not runner
            or not _matches_expression(launches[0].func, "asyncio.create_subprocess_exec")):
        problems.append(f"{orca.path}: 须恰有一处 asyncio.create_subprocess_exec，且只能在 _run() 中")
        return
    launch = launches[0]
    refs = _references(orca, "argv", scope=runner)
    if (len(launch.args) != 1 or not isinstance(launch.args[0], ast.Starred)
            or refs != [launch.args[0].value] or not _unrebound_parameter(orca, runner, "argv")):
        problems.append(f"{orca.path}:{launch.lineno}: 子进程参数须原样使用 _run() 的 *argv 形参")
    stdin = [kw.value for kw in launch.keywords if kw.arg == "stdin"]
    if (len(stdin) != 1 or not _matches_expression(stdin[0], "asyncio.subprocess.DEVNULL")
            or any(kw.arg is None for kw in launch.keywords)):
        problems.append(f"{orca.path}:{launch.lineno}: 子进程 stdin 须接空，不得展开额外关键字参数")


def _check_orca_timeout(orca: FileIndex, runner: ast.AST, problems: list[str]) -> None:
    _check_transport_timeout(orca, ORCA_TIMEOUT, problems, scope=runner)
    waits = _references(orca, "communicate", scope=runner)
    if len(waits) == 1:
        call = orca.parent[id(waits[0])]
        awaited = orca.parent.get(id(call))
        if isinstance(awaited, ast.Await) and _matches_expression(awaited, "await child.communicate()"):
            for child, parent in orca.ancestors(awaited):
                if (isinstance(parent, ast.AsyncWith) and child in parent.body
                        and any(_matches_expression(item.context_expr, f"asyncio.timeout({ORCA_TIMEOUT})")
                                for item in parent.items)):
                    return
    problems.append(f"{orca.path}: 子进程等待须由 asyncio.timeout({ORCA_TIMEOUT}) 限定")


def _inside_loop(index: FileIndex, node: ast.AST) -> bool:
    loops = (ast.For, ast.AsyncFor, ast.While, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
    return any(isinstance(parent, loops) for _, parent in index.ancestors(node))


def _check_orca_send_verification(
    orca: FileIndex, submit: ast.AsyncFunctionDef, send: ast.Call, problems: list[str],
) -> None:
    send_block = next(child for child, parent in orca.ancestors(send) if parent is submit)
    preceding = submit.body[:submit.body.index(send_block)]
    if (_unrebound_parameter(orca, submit, "verify")
            and any(isinstance(stmt, ast.If) and _matches_expression(stmt.test, "not await verify()")
                    and len(stmt.body) == 1 and isinstance(stmt.body[0], ast.Return) for stmt in preceding)):
        return
    problems.append(f"{orca.path}:{send.lineno}: Orca 发送前须复核窗口绑定")


def _check_orca_commands(orca: FileIndex, submit: ast.AsyncFunctionDef, problems: list[str]) -> None:
    """Every use of _run is one of the three calls in submit(), outside loops."""
    if not _unrebound_parameter(orca, submit, "text"):
        problems.append(f"{orca.path}: submit() 的 text 形参不得重新赋值")
    finder = _function(orca, "_find")
    body = _body(finder) if finder is not None else []
    resolve = 'executables.find("orca", candidates=executables.orca_candidates())'
    if len(body) != 1 or not isinstance(body[0], ast.Return) or not _matches_expression(body[0].value, resolve):
        problems.append(f"{orca.path}: _find() 须使用 Orca 可执行文件查找器")
    allowed = {
        ast.dump(ast.parse(f'[binary, "terminal", "{op}", "--terminal", pane.handle{flags}, '
                           '"--environment", "local", "--json"]', mode="eval").body): op
        for op, flags in ORCA_COMMAND_FLAGS.items()
    }
    commands: Counter = Counter()
    for ref in _references(orca, "_run"):
        call = orca.parent[id(ref)]
        if (not isinstance(call, ast.Call) or call.func is not ref or len(call.args) != 1 or call.keywords
                or _enclosing_function(orca, call) is not submit
                or not isinstance(orca.parent.get(id(call)), ast.Await)):
            problems.append(f"{orca.path}:{ref.lineno}: _run() 只许由 submit() 直接等待，传入单个参数列表")
            continue
        argv = call.args[0]
        if not isinstance(argv, ast.List) or (op := allowed.get(ast.dump(argv))) is None:
            problems.append(f"{orca.path}:{call.lineno}: Orca 只许执行固定的本机命令 terminal show/read/send")
            continue
        commands[op] += 1
        if not _bound_to_expression(orca, argv.elts[0], "await asyncio.to_thread(_find)"):
            problems.append(f"{orca.path}:{call.lineno}: Orca 命令须使用 Orca 可执行文件查找器的返回值")
        if _inside_loop(orca, call):
            problems.append(f"{orca.path}:{call.lineno}: Orca 的 {op} 命令不得在循环中执行")
        if op == "send":
            _check_orca_send_verification(orca, submit, call, problems)
    if commands != Counter(ORCA_COMMAND_FLAGS.keys()):
        problems.append(f"{orca.path}: Orca 的 show、read、send 命令须各恰好一次，现为 {dict(commands)}")


def _check_orca_offers(codex: FileIndex, problems: list[str]) -> None:
    """One direct path on first delivery, one guarded follow-up for an existing queue."""
    sites = {
        "CodexTransport.deliver": "self.offer_orca(target, push)",
        "CodexReservations._offer_queued": "transport.offer_orca(existing, root, pending)",
    }
    for ref in _references(codex, "offer_orca"):
        call = codex.parent.get(id(ref))
        expected = sites.pop(codex.scope_name(ref), None)
        if (not expected or not isinstance(call, ast.Call) or not _matches_expression(call, expected)
                or not isinstance(codex.parent.get(id(call)), ast.Await) or _inside_loop(codex, call)):
            problems.append(f"{codex.path}:{ref.lineno}: offer_orca() 只许首投和已排队的合并提醒各直接调用一次")
    if sites:
        problems.append(f"{codex.path}: 缺少受检的 offer_orca() 调用：{', '.join(sites)}")


def _check_orca_caller(codex: FileIndex, problems: list[str]) -> None:
    """Only the checked standalone-window branch can send the dedicated pointer."""
    _check_orca_offers(codex, problems)
    attrs = [codex.parent[id(ref)] for ref in _references(codex, "orca")]
    submits = [node for node in attrs if _matches_expression(node, "orca.submit")]
    attr = submits[0] if len(submits) == 1 else None
    call = codex.parent.get(id(attr))
    if (not isinstance(call, ast.Call) or call.func is not attr or len(call.args) != 3
            or not isinstance(codex.parent.get(id(call)), ast.Await)
            or codex.scope_name(call) != "CodexTransport.offer_orca"
            or any(node is not attr and not _matches_expression(node, "orca.QueueFallback") for node in attrs)
            or _wake_package_import(codex, "orca", codex.scope[id(call)]) is None):
        problems.append(f"{codex.path}: orca.submit() 只许在 CodexTransport.offer_orca() 中直接调用一次")
        return
    if _inside_loop(codex, call):
        problems.append(f"{codex.path}:{call.lineno}: orca.submit() 不得在循环中调用")
    pane, writer, text = call.args
    if not _matches_expression(pane, "view.orca_pane") or not _matches_expression(writer, "writer"):
        problems.append(f"{codex.path}:{call.lineno}: orca.submit() 须使用已核实的 view.orca_pane 与 writer")
    if (not _matches_expression(text, f"template.{ORCA_POINTER}(push.codex_wake_id)")
            or _wake_package_import(codex, "template", codex.scope[id(call)]) is None):
        problems.append(f"{codex.path}:{call.lineno}: orca.submit() 的 text "
                        f"只许使用 template.{ORCA_POINTER}(push.codex_wake_id)")
    if (len(call.keywords) != 1 or call.keywords[0].arg != "verify"
            or not _matches_expression(call.keywords[0].value, "partial(_still_bound, target, writer, view, pending)")):
        problems.append(f"{codex.path}:{call.lineno}: orca.submit() 的 verify 须复核同一窗口绑定")

    terms = []
    for child, parent in codex.ancestors(call):
        if isinstance(parent, ast.If) and child in parent.body:
            test = parent.test
            terms.extend(test.values if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And) else [test])
    missing = [guard for guard in ORCA_CALL_GUARDS if not any(_matches_expression(term, guard) for term in terms)]
    if missing:
        problems.append(f"{codex.path}:{call.lineno}: orca.submit() 缺少必要条件：{'、'.join(missing)}")


def check_orca_command(push: dict[str, FileIndex], problems: list[str]) -> None:
    orca = push.get(ORCA_TRANSPORT)
    if orca is None:
        problems.append(f"{ORCA_TRANSPORT}: 缺失（Orca 传输，I26 ③ ⑨ 的锚点）")
        return
    runner, submit = _function(orca, "_run"), _function(orca, "submit")
    if not isinstance(runner, ast.AsyncFunctionDef) or not isinstance(submit, ast.AsyncFunctionDef):
        problems.append(f"{orca.path}: 缺少 Orca 的 _run() 或 submit()")
        return
    _check_orca_exec(orca, runner, problems)
    _check_orca_timeout(orca, runner, problems)
    _check_orca_commands(orca, submit, problems)
    if CODEX_TRANSPORT in push:
        _check_orca_caller(push[CODEX_TRANSPORT], problems)


def main() -> int:
    problems: list[str] = []
    definitions: dict[str, list[str]] = {}
    seen_sites: Counter = Counter()
    callers: Counter = Counter()
    cursor_calls: Counter = Counter()
    transport_users: Counter = Counter()
    push: dict[str, FileIndex] = {}
    cap_indexes: list[FileIndex] = []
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
        check_cursor_calls(index, problems, cursor_calls)
        check_mcp_file(index, problems)
        if _is_push_file(path):
            push[path] = index
            cap_indexes.append(index)
        elif path in SILENCE_FILES:
            cap_indexes.append(index)
        if path == API_MODULE:
            check_api_module(tree, problems)
    if not (ROOT / API_MODULE).is_file():
        problems.append(f"{API_MODULE}: 缺失")
    check_scrub_module(problems, definitions)
    identity_files = check_identity_files(problems)
    _check_cursor_counts(cursor_calls, problems)
    check_push_caps(cap_indexes, problems)
    push_files = check_push_code(push, problems, callers)
    delivery_files = check_push_package(push, problems)
    check_codex_command(push.get(CODEX_TRANSPORT), problems)
    check_orca_command(push, problems)
    check_transport_users(problems, transport_users)
    for site in sorted(set(NOT_LAUNCHED) | IN_PROCESS | RUNTIME_HANDOFFS | {(PROCESS, "child_env", SCRUB_CALL)}):
        if seen_sites[site] == 0:
            problems.append(f"{site[0]} {site[1]}: 登记项已找不到对应的 API 模块字符串，删掉这条登记")
        elif seen_sites[site] > 1:
            problems.append(f"{site[0]} {site[1]}: 登记项 {site[2]!r} 命中 {seen_sites[site]} 处；"
                            "一条登记只覆盖一个字符串，多出的那处要么带剔除后的环境拉起，要么单独登记")
    if problems:
        print("\n".join(problems))
        return 1
    print(f"{parsed} 个 .py 文件，{launches} 处拉起 API 全部带剔除后的环境，API 模块首句自清；"
          "必剔名单齐全，token 变量名零外引；unix socket 只在 CC 传输、Codex 共享后端与 VS Code 只读快照；"
          f"身份模块 {identity_files} 个文件不写水位；"
          f"推送代码 {push_files} 个文件：入口唯一调用点、开关判断在前、无后台无重试、常量有上限、"
          "水位调用点封闭、工具面不开口、来源分界集中在规格表；"
          f"模板与 CC 传输 {delivery_files} 个文件：投递体只由渲染函数生成、帧只有 type 与 message.content；"
          "Codex 传输：正文只由渲染函数生成，codex queue 命令形状固定、不经 shell、"
          "不带 --resume/--remote；Orca 只用固定本机命令读取窗口和发送一次带唤醒 ID 的指针")
    return 0


if __name__ == "__main__":
    sys.exit(main())

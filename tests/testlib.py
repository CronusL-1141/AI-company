"""Shared test helpers (importable — `tests` is on pythonpath)."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import importlib
import importlib.util
import io
import json
import os
import re
import runpy
import shlex
import shutil
import subprocess
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from pathlib import Path

# Two Bash lines that tear nothing down, as the teardown guard blocked them on a saturated machine (task
# a13520b9), directories renamed: an e2e run in the background inside a Claude Code worktree, and a
# patch-test-restore round inside an in-repo worktree that removes its one backup file.
BACKGROUND_E2E_LINE = (
    'L=/tmp/tmp.aWb7ZBZHvd; cd "/srv/app/.claude/worktrees/ui-users/app/web" && date +%s > $L/e2e-start; rc=0; '
    "(VV_E2E_PORT=5320 pnpm e2e) > $L/full-e2e.log 2>&1 || rc=$?; date +%s >> $L/e2e-start; "
    'echo "e2e ${rc}"; (exit ${rc})'
)
PATCH_AND_TEST_LINE = (
    'cd "/srv/my repo/.worktrees/rest-boundary" && f=src/aiteam/cli/commands/up_cmd.py && cp "$f" /tmp/up_cmd.bak '
    "&& python3 - \"$f\" <<'EOF'\n"
    "import sys; p=sys.argv[1]; s=open(p).read()\n"
    "s=s.replace('if value in (API_HOST, _ALL_INTERFACES):','if value in (API_HOST, _ALL_INTERFACES, \"::\"):'); "
    'open(p,"w").write(s)\n'
    "EOF\n"
    'PYTHONPATH=src python3 -m pytest tests/unit/cli/test_up_cmd_host.py -q 2>&1 | grep -E "passed|failed"; '
    'cp /tmp/up_cmd.bak "$f" && rm /tmp/up_cmd.bak && PYTHONPATH=src python3 -m pytest '
    'tests/unit/cli/test_up_cmd_host.py -q 2>&1 | grep -E "passed|failed"; '
    '(bash scripts/check_invariants.sh > /tmp/rb-inv.log 2>&1; echo "invariants rc=$?"; tail -1 /tmp/rb-inv.log)'
)


# A scratch repository's git: a fixed identity, no signing, master as the first branch.
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
       "-c", "init.defaultBranch=master"]


def git(repo, *args: str) -> str:
    """Run git in ``repo`` (a scratch repository), fail on a non-zero exit, return stdout."""
    return subprocess.run([*GIT, "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


SCRIPTS =Path(__file__).resolve().parent.parent / "scripts"


def script_module(name: str) -> types.ModuleType:
    """A module of scripts/ (a machine check, or what the checks share), loaded from its
    file without putting scripts/ on sys.path."""
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def home_env(path) -> dict[str, str]:
    """The variables that make ``path`` the home folder: HOME, and USERPROFILE (what Windows expands ``~`` from)."""
    return {"HOME": str(path), "USERPROFILE": str(path)}


def use_home(monkeypatch, path) -> None:
    """Make ``path`` this test's home folder on every platform (``home_env`` through ``monkeypatch``)."""
    for name, value in home_env(path).items():
        monkeypatch.setenv(name, value)


def copy_codex_adapter_scripts(source: Path, target: Path) -> None:
    """Use the adapter's script inventory for temporary source trees."""
    scripts = runpy.run_path(str(source / "scripts/codex_adapter.py"))["ADAPTER_SCRIPTS"]
    (target / "scripts").mkdir()
    for relative in scripts:
        shutil.copy2(source / relative, target / relative)


def host_stdin(text: str) -> io.TextIOWrapper:
    """A hook's stdin as the host gives it: UTF-8 bytes under a text layer (hooks read ``sys.stdin.buffer``)."""
    return io.TextIOWrapper(io.BytesIO(text.encode("utf-8")), encoding="utf-8")


#: The CLI's environment in a terminal that shows styles. typer styles its help and errors there, and
#: wherever GITHUB_ACTIONS, FORCE_COLOR or PY_COLORS is set: on a GitHub runner "--json" comes out as
#: a styled "-" and a styled "-json". A test of what the CLI says runs it so
#: (``CliRunner(env=STYLED_TERMINAL)``) and reads ``plain(...)``, on every machine alike.
STYLED_TERMINAL = {"FORCE_COLOR": "1"}
_ANSI_ESCAPE = re.compile(r"\x1b\[[;?0-9]*[A-Za-z]")


def plain(text: str) -> str:
    """``text`` as the reader of a terminal sees it: the ANSI styling removed."""
    return _ANSI_ESCAPE.sub("", text)


#: On-disk Codex evidence fixtures (see tests/fixtures/codex/README.md).
CODEX_FIXTURES = Path(__file__).parent / "fixtures" / "codex"

#: How often a stub server's loop checks for shutdown(). serve_forever's default
#: of 0.5s is how long every shutdown() then idles: 0.5s per stub, ~78s per run.
STUB_POLL_INTERVAL = 0.01


def serve_in_background(server) -> threading.Thread:
    """Start ``server.serve_forever`` on a daemon thread and return the thread.

    Teardown stays with the caller (``shutdown()`` / ``server_close()`` / ``join()``).
    """
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": STUB_POLL_INTERVAL}, daemon=True,
    )
    thread.start()
    return thread


def call_tool(mcp, name: str, arguments: dict) -> dict:
    """Call an MCP tool through FastMCP and return the JSON body a host reads from it."""
    result = asyncio.run(mcp.call_tool(name, arguments))
    blocks = result[0] if isinstance(result, tuple) else result
    return json.loads(blocks[0].text)


def http_bytes(api: str, method: str, path: str, body: dict | None = None,
               headers: dict | None = None) -> tuple[int, bytes]:
    """One JSON request to a test API: status and raw response body, error statuses included."""
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(api + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def http_json(api: str, method: str, path: str, body: dict | None = None,
              headers: dict | None = None) -> tuple[int, dict]:
    """``http_bytes`` with the body parsed as JSON (an empty body as {})."""
    status, raw = http_bytes(api, method, path, body, headers)
    return status, json.loads(raw.decode() or "{}")


def make_team(payload: dict | None = None, **overrides) -> dict:
    """Create a team for test setup, straight through the injected repository.

    ``POST /api/teams`` was retired 2026-07-27 (batch 7): in production a team is
    only ever minted by the hook chain (SubagentStart auto-enrolment / workflow
    ingest), never over HTTP. Tests therefore mint theirs the same way — through
    the repository the app is already wired to (``deps._repository``), which the
    ``app_client`` / ``integration_client`` fixtures set up.

    Takes the same body dict the retired route accepted, so call sites read the
    same as before. Returns the created team as a plain dict.
    """
    from aiteam.api import deps

    body = dict(payload or {})
    body.update(overrides)
    name = body.pop("name")
    mode = body.pop("mode", "coordinate")
    config = body.pop("config", None)
    repo = deps._repository
    if repo is None:  # pragma: no cover — misuse guard
        raise RuntimeError("make_team() requires an app fixture that sets deps._repository")
    team = asyncio.get_event_loop().run_until_complete(
        repo.create_team(name=name, mode=mode, config=config, **body)
    )
    return team.model_dump()


# ============================================================
# Agent template guard - shared by every test that asserts a
# hardcoded subagent_type is real.
# ============================================================


def shipped_template_names() -> set[str]:
    """Frontmatter names of the templates shipped in ``plugin/agents``.

    Deliberately the shipped directory only, not the live three-source catalogue:
    the guard has to give the same answer on a CI box with no ``~/.claude/agents``.

    Parsing goes through the production parser (``parse_template``), never a regex.
    A regex such as ``^name:\\s*(\\S+)`` skips a template that declares no name and
    then happily matches a ``name:`` line inside another template's body - the guard
    set silently shrinks and gains a name nobody can spawn. The count assertion below
    is what makes that failure loud.
    """
    from aiteam.services.agent_template_registry import PLUGIN_AGENTS_DIR, parse_template

    files = sorted(PLUGIN_AGENTS_DIR.glob("*.md"))
    assert files, f"no agent templates found under {PLUGIN_AGENTS_DIR}"
    parsed = [(f, parse_template(f)) for f in files]
    unparsed = [f.name for f, meta in parsed if not meta]
    assert not unparsed, f"templates that failed to parse (catalogue would drop them): {unparsed}"
    names = {str(meta["name"]) for _f, meta in parsed if meta}
    assert len(names) == len(files), (
        f"parsed {len(names)} distinct template names from {len(files)} *.md files - "
        "a name collision or a parse fallback is hiding a template"
    )
    return names


def spawnable_subagent_types() -> set[str]:
    """What a subagent_type hardcoded *in this repo* is allowed to be.

    Shipped templates plus the single sanctioned fallback constant. CC's own built-in
    types are NOT enumerated here: the list is unknowable and moves with every CC
    release, which is exactly why the runtime check only warns. This set governs
    static assertions about repo-hardcoded names, nothing else.
    """
    from aiteam.services.agent_template_registry import FALLBACK_SUBAGENT_TYPE

    return shipped_template_names() | {FALLBACK_SUBAGENT_TYPE}


class ToolCapture:
    """Stands in for the MCP server at registration: keeps each decorated tool function by name."""

    def __init__(self):
        self.tools = {}

    def tool(self, *args, **kwargs):
        def decorate(fn):
            self.tools[fn.__name__] = fn
            return fn
        return decorate


# What channel outputs no longer say about the messages they carry: a channel is a plain
# message channel (maintainer ruling 12-12, task 0897e062).
CHANNEL_FRAMING = ("引用数据", "不是指令", "不代表用户授权", "quoted data", "not instructions")


def channel_framing(text: str) -> list[str]:
    """The framing phrases found in ``text``; [] when it states only the facts."""
    return [phrase for phrase in CHANNEL_FRAMING if phrase in text]


# ============================================================
# Production's time limits - every test runs unhurried.
# ============================================================

# Production races some steps against a wall clock, and one that runs out answers
# differently: a notice detector against its own ``timeout_s`` and its hook event's deadline
# ("no data": nothing given or cleared), a channel send's reply against the wake decisions
# ("pending"), a Codex tool hint against its lookup (no hint), the check of an acknowledged
# Codex input against its limit (the prompt goes through), a hook against its POST timeout
# (timeout_after_send) or its own budgets (a completion stays queued). A busy machine runs
# them out, so a test that only uses such a step would answer differently under load.
#
# So no test runs them by default: tests/conftest.py applies ``unhurried`` to every test, a
# new one included. In the test process the limits listed below are at least UNHURRIED_S;
# a hook script a test starts runs on a clock HOOK_SLOWDOWN times slower
# (tests/unhurried_hook.py). A test of a limit itself asks for the ``production_limits``
# fixture, or sets that one limit back to production's value, or moves the event loop's
# clock past it (``jump_loop_clock``); a test of a hook's wait for the API starts that hook
# inside ``production_socket_timeouts()``.
UNHURRIED_S = 10.0

#: How many times slower a hook started by a test keeps time: the shortest budget a hook
#: gives its own work (0.1 s, a Codex outbox transaction) lasts UNHURRIED_S.
HOOK_SLOWDOWN = 100

#: The named limits in the test process: (module, attribute), each lifted to UNHURRIED_S. A limit
#: is a step raced against the wall clock that answers differently once its time runs out (a
#: timeout, a budget, a lock wait, a threshold on how long a step took), set below UNHURRIED_S in
#: production and read where it is used, so the module named is the one that reads it. Not here:
#: intervals, pauses, grace periods before a kill, cache lifetimes, ages and windows, which
#: answer the same however busy the machine is; limits of UNHURRIED_S or more; a share of
#: another limit (the state reaper's per-step reserve, the port probe's per-attempt slice); and
#: the sync nodes', which run in processes of their own.
NAMED_LIMITS = (
    # A channel send's reply, a Codex tool hint and the check of an acknowledged Codex input.
    ("aiteam.api.routes.channels", "_WAKE_RECEIPT_SECONDS"),  # a send's reply waits for wake decisions
    ("aiteam.api.wake_push.receipts", "_TURN_LOOKUP_SECONDS"),
    ("aiteam.api.wake_push.observer", "_HINT_BUDGET_S"),  # a Codex tool hint: claim, age
    ("aiteam.api.wake_push.observer", "_HINT_MAX_AGE_S"),
    ("aiteam.storage.wake_push", "_HINT_QUERY_TIMEOUT_S"),  # and its lookup in the store
    ("aiteam.storage.wake_push", "_HINT_LOCK_WAIT_S"),
    ("aiteam.api.wake_push.observer", "_ACKNOWLEDGED_CHECK_S"),  # the check of an acknowledged Codex input
    # Wake pushes: a Claude Code inbox write, a Codex first turn's database, a withdrawal, Orca.
    ("aiteam.api.wake_push.claude_code", "WRITE_BUDGET_S"),
    ("aiteam.api.wake_push.codex_first_turn", "_BUSY_TIMEOUT_SECONDS"),
    ("aiteam.api.wake_push.codex_withdraw", "_WITHDRAW_TIMEOUT_SECONDS"),
    ("aiteam.api.wake_push.orca", "ORCA_TIMEOUT_SECONDS"),
    # Lock waits.
    ("aiteam.api.launch_arrivals", "_START_LOCK_WAIT_S"),  # a Codex session start's arrival
    ("aiteam.services.notices.identity_note", "LOCK_WAIT_S"),
    ("aiteam.storage.local_service", "LOCK_PATIENCE_S"),  # the local service's lock file
    ("aiteam.api.state_reaper", "EXIT_WRITE_BUDGET_SECONDS"),  # the reaper's lease release
    # The API's shutdown: background work drained, diagnostics flushed, the WAL checkpointed.
    ("aiteam.api.deps", "BACKGROUND_DRAIN_TIMEOUT_SECONDS"),
    ("aiteam.api.deps", "ASSET_DRAIN_TIMEOUT_SECONDS"),
    ("aiteam.api.routes.system", "DIAGNOSTICS_FLUSH_SECONDS"),
    ("aiteam.api.routes.system", "WAL_CHECKPOINT_TIMEOUT_SECONDS"),
    # How long a hook request may take before the ingest ledger calls it slow.
    ("aiteam.api.middleware", "_HOOK_SLOW_SECONDS"),
    # Reads with a budget: git in a worktree, listeners of a port, the MCP host's hold probe and
    # its report, the data-directory walk, Codex usage on disk, an account capture's usage read
    # and its lease release.
    ("aiteam.api.worktree_probe", "_GIT_TIMEOUT"),
    ("aiteam.runtime.listeners", "_LOOKUP_SECONDS"),
    ("aiteam.mcp._base", "_HOLD_PROBE_TIMEOUT_S"),
    ("aiteam.mcp._alwaysload", "_REPORT_TIMEOUT_S"),
    ("aiteam.cli.commands.paths_cmd", "_WALK_SECONDS"),
    ("aiteam.services.codex_local_usage", "_MAX_SCAN_SECONDS"),
    ("aiteam.services.codex_account_capture", "_USAGE_TIMEOUT_SECONDS"),
    ("aiteam.services.account_monitor", "_RELEASE_DEADLINE_SECONDS"),
)

_HOOK_RUNNER = Path(__file__).with_name("unhurried_hook.py")


def unhurried(monkeypatch) -> None:
    """Lift production's time limits for this test: in the test process (NAMED_LIMITS,
    every notice detector's) and in every hook script it starts (through the command every
    process the test starts runs, tests/child_processes.py)."""
    import child_processes  # not at the top: tests/conftest.py imports this module before aiteam may load

    for module, name in NAMED_LIMITS:
        monkeypatch.setattr(importlib.import_module(module), name, UNHURRIED_S)
    _lift_notice_limits(monkeypatch)
    monkeypatch.setattr(child_processes, "rewrite", unhurried_command)


def _lift_notice_limits(monkeypatch) -> None:
    """Every registered detector's timeout and every hook event's notice deadline."""
    from aiteam.services.notices import detectors, ledger

    for detector in detectors.REGISTRY:
        monkeypatch.setattr(type(detector), "timeout_s", UNHURRIED_S)
    for event in ledger.DEADLINE_S:
        monkeypatch.setitem(ledger.DEADLINE_S, event, UNHURRIED_S)


#: How many times longer than production a hook started now waits for the API.
_socket_slowdown = contextvars.ContextVar("socket_slowdown", default=HOOK_SLOWDOWN)


@contextlib.contextmanager
def production_socket_timeouts():
    """Hooks started inside wait for the API only as long as production does; the rest of
    their clock stays slow, so their other budgets do not run out on a busy machine."""
    token = _socket_slowdown.set(1)
    try:
        yield
    finally:
        _socket_slowdown.reset(token)


def unhurried_command(args, cwd=None):
    """The command a test's process runs for ``args`` (started in ``cwd``): a hook script run by
    Python moves onto the slow clock (tests/unhurried_hook.py), any other command stays as it is.

    A hook script is a ``.py`` file in a folder holding hook_core.py, as every hooks folder
    does (the plugin's, the package's, Codex's, an installed copy).
    """
    if isinstance(args, (str, bytes, os.PathLike)) or len(args) < 2:
        return args
    python, script = (os.fsdecode(part) for part in args[:2])
    folder = os.path.join(os.fsdecode(cwd or os.curdir), os.path.dirname(script))
    if not (Path(python).name.lower().startswith("python") and script.endswith(".py")
            and os.path.isfile(os.path.join(folder, "hook_core.py"))):
        return args
    return [python, str(_HOOK_RUNNER), str(HOOK_SLOWDOWN), str(_socket_slowdown.get()), *args[1:]]


async def jump_loop_clock(seconds: float) -> None:
    """The event loop's clock moves ``seconds`` ahead while this waits, with no real wait.

    Every timer due by then (a time limit among them) fires, and a cancellation it sends to
    this task lands here, as in a coroutine that slept that long; later timers keep their
    distance. Concurrent jumps add up.
    """
    loop = asyncio.get_running_loop()
    clock = loop.time
    if not hasattr(clock, "jumped"):  # the first jump on this loop puts a movable clock in front
        real = clock

        def clock() -> float:
            return real() + clock.jumped

        clock.jumped = 0.0
        loop.time = clock
    clock.jumped += seconds
    await asyncio.sleep(0)  # the loop's next turn runs the timers now due
    await asyncio.sleep(0)  # and a cancellation from them lands here


# The config folder, Codex home and data directory of whoever runs the tests: tests/conftest.py
# drops them before any test, so a run inside a session behaves like one in a plain terminal.
HOST_LOCATION_ENV = ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "AITEAM_DATA_DIR")


# ============================================================
# The caller's environment - what tests/conftest.py keeps from
# the tests, beyond the host locations and session variables.
# These lists are test-only: they are not session variables, so
# neither aiteam.session_env nor tests/scrubbed-env-names.txt has them.
# ============================================================

#: XDG base directories win over the redirected HOME (hook_core's state directory, the
#: release-check cache), so a caller's would take tests to the caller's real state and cache.
XDG_BASE_DIRS = ("XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME")

#: AITEAM_* names the suite reads from its caller on purpose, kept: opt-ins named AITEAM_TEST_*,
#: CI's demand that the sdist backend be installed, where external-exec tests leave evidence.
TEST_INPUT_PREFIX = "AITEAM_TEST_"
REQUIRE_HATCHLING = "AITEAM_REQUIRE_HATCHLING"
TEST_INPUTS = frozenset({REQUIRE_HATCHLING, "AITEAM_EXTERNAL_EVIDENCE_DIR"})

#: What a scheduler hands the test runner itself: its options and plugins, testlock's run and
#: slots, the remote runner's settings. CI is not among them: tests read it on purpose.
RUNNER_ENV = ("PYTEST_ADDOPTS", "PYTEST_PLUGINS")
RUNNER_ENV_PREFIXES = ("TESTLOCK_", "RT_")


def inherited_settings(names) -> list[str]:
    """Of ``names``, the caller's settings of the code under test: XDG base directories and AITEAM_*
    except the test inputs. tests/conftest.py drops them before the first aiteam import; a test
    that needs one sets it itself."""
    return sorted(name for name in names if name in XDG_BASE_DIRS or (
        name.startswith("AITEAM_") and not name.startswith(TEST_INPUT_PREFIX) and name not in TEST_INPUTS))


def runner_variables(names) -> list[str]:
    """Of ``names``, the scheduler's variables for the runner. xdist workers and testlock's slot plugin
    read them at start-up, so tests/conftest.py leaves them through loading and hides them only while
    each test runs, from the test and every process it starts."""
    return sorted(name for name in names if name in RUNNER_ENV or name.startswith(RUNNER_ENV_PREFIXES))


def hatchling(module: str) -> types.ModuleType:
    """A module of the real build backend: skipped where it is not installed, an error where CI requires it."""
    name = "hatchling." + module
    if os.environ.get(REQUIRE_HATCHLING, "").strip() not in ("", "0"):
        return importlib.import_module(name)  # a missing backend fails, never skips
    import pytest

    return pytest.importorskip(name, reason=f"hatchling is a dev extra; CI sets {REQUIRE_HATCHLING}=1")


# ============================================================
# Launching-session environment - shared by every test that
# proves a launched process does not inherit it.
# ============================================================

#: Stand-ins for what a Claude Code or Codex session puts in its children's environment:
#: the inbox socket and token, the session ids, credential and markers, the project and thread. All
#: values are fake. The names are spelled out here, not taken from aiteam.session_env, so
#: dropping a name from the production list turns these tests red.
FAKE_SESSION_ENV = {
    "CLAUDE_CODE_MESSAGING_SOCKET": "/nonexistent/cc-socks/fake.sock",
    "CLAUDE_CODE_MESSAGING_TOKEN": "fake-token-for-tests",
    "CLAUDE_CODE_SESSION_ID": "00000000-0000-4000-8000-0000000000a1",
    "CLAUDE_SESSION_ID": "00000000-0000-4000-8000-0000000000a2",
    "CLAUDE_CODE_REMOTE_SESSION_ID": "cse_fake_remote_session",
    "CLAUDE_CODE_REMOTE_SESSION_UUID": "00000000-0000-4000-8000-0000000000a4",
    "CLAUDE_CODE_BRIDGE_SESSION_ID": "fake-bridge-session",
    "CLAUDE_CODE_CLOUD_SESSION_ID": "fake-cloud-session",
    "CLAUDE_CODE_HOST_SESSION_ID": "fake-host-session",
    "CLAUDE_RUNNER_SESSION_ID": "session_fake_runner",
    "CLAUDE_RUNNER_SESSION_UUID": "00000000-0000-4000-8000-0000000000a5",
    "CLAUDE_CODE_SESSION_ACCESS_TOKEN": "fake-session-access-token",
    "CLAUDE_SESSION_INGRESS_TOKEN_FILE": "/nonexistent/session-ingress-token",
    "CLAUDE_CODE_SESSION_KIND": "bg",
    "CLAUDE_CODE_SESSION_NAME": "fake-launcher-name",
    "CLAUDECODE": "1",
    "CLAUDE_CODE_ENTRYPOINT": "cli",
    "CLAUDE_CODE_CHILD_SESSION": "1",
    "CLAUDE_CODE_SESSION_ATTENDED": "1",
    "CLAUDE_PID": "4242",
    "CLAUDE_CODE_LAUNCHED_BY_SESSION_IDS": "00000000-0000-4000-8000-0000000000a7",
    "CLAUDE_CODE_CHILD_NOTES_DIR": "/nonexistent/launching-session-child-notes",
    "CLAUDE_PROJECT_DIR": "/nonexistent/launching-session-project",
    "CODEX_THREAD_ID": "00000000-0000-7000-8000-0000000000a3",
    "CODEX_SESSION_ID": "00000000-0000-7000-8000-0000000000a6",
}

_ENV_ENTRY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")


def initial_env_names(pid: int) -> set[str]:
    """Variable names in a live process's initial environment block.

    This is what the process was started with, kept by the kernel from exec time:
    later edits to its own os.environ do not show here, so it tells what the
    launcher passed. macOS reads it with ``ps -Eww``, Linux from /proc. Only names
    are returned; values never leave this function.
    """
    if sys.platform == "darwin":
        listing = subprocess.run(
            ["ps", "-Eww", "-p", str(pid), "-o", "command="],
            capture_output=True, text=True, timeout=10, check=True,
        ).stdout
        return {token.split("=", 1)[0] for token in listing.split() if _ENV_ENTRY.match(token)}
    raw = Path(f"/proc/{pid}/environ").read_bytes()
    return {entry.split(b"=", 1)[0].decode() for entry in raw.split(b"\0") if b"=" in entry}



def python_launcher(path: Path, *options: str) -> Path:
    """Make ``path`` an executable that runs this interpreter with ``options``, for a program that is
    told which python to run. Not a symlink: a venv's interpreter reached through a link elsewhere no
    longer finds its venv, nor the packages in it (the remote test boxes run from a venv)."""
    path.write_text(f'#!/bin/sh\nexec {shlex.join([sys.executable, *options])} "$@"\n', encoding="utf-8")
    path.chmod(0o755)
    return path


# ============================================================
# Processes released at one instant - shared by the concurrency
# tests that need every process racing at once.
# ============================================================

#: How long ``release_together`` waits for every process to park on the gate.
PARK_TIMEOUT_S = 60

#: The child's half of ``release_together``, put before the child's own program:
#: ``park_on_gate(gate)`` says the process is ready (its imports done), then waits for the
#: gate. A gate that never opens ends the process (exit 3) rather than let it outlive the parent.
PARK_ON_GATE = f'''
import os, sys, time


def park_on_gate(gate):
    open(os.path.join(gate + ".ready", str(os.getpid())), "x").close()
    deadline = time.monotonic() + {2 * PARK_TIMEOUT_S}
    while not os.path.exists(gate):
        if time.monotonic() > deadline:
            sys.exit(3)
        time.sleep(0.001)
'''


def release_together(commands: list[list[str]], gate: Path, env: dict[str, str]) -> list[int]:
    """Start every command, wait until each has parked on ``gate`` (PARK_ON_GATE), open the gate,
    and return the exit codes. Every process is reaped on every path.

    The race starts only once all of them are ready, however slowly a loaded machine starts them;
    a fixed pause opened the gate on whichever had made it by then.
    """
    ready = Path(f"{gate}.ready")
    ready.mkdir()
    procs: list[subprocess.Popen] = []
    try:
        for command in commands:
            procs.append(subprocess.Popen(command, env=env))
        deadline = time.monotonic() + PARK_TIMEOUT_S
        while (parked := len(os.listdir(ready))) < len(procs):
            gone = [proc.returncode for proc in procs if proc.poll() is not None]
            assert not gone, f"{len(gone)} exited before the gate opened: {gone}"
            assert time.monotonic() < deadline, f"{parked} of {len(procs)} parked in {PARK_TIMEOUT_S}s"
            time.sleep(0.005)
        gate.touch()
        return [proc.wait(60) for proc in procs]
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait()

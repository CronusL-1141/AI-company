#!/usr/bin/env python3
"""Release check: install, update and roll back on this machine the way a user does, end to end.

Three user paths of one commit (default: HEAD of this checkout), each from a fresh clone:

* fresh: ``python install.py``;
* update: the previous release (default: the latest tag before the commit) installed by
  its own ``install.py``, then ``install.py --update``, which runs that release's own
  updater and pulls the commit from a local origin;
* rollback, on top of the update: ``install.py --rollback`` while another process holds
  ``CURRENT`` open for a moment (design L17), then ``install.py --update`` back to the commit.

After each path: the installer exited 0; settings.json registers exactly the hook surface
of the commit; ``CURRENT`` names the commit's version folder, which holds every file its
manifest records byte for byte, with a stub under every registered entry; every registered
hook command runs the way Claude Code runs it (``sh -c``; Git Bash on Windows) with a
representative event on stdin, exits 0 and prints no traceback; the service answers every
hook Claude Code posts itself, at the address it is registered with; the MCP server, started
from the command the installer registered, lists its tools and reports the commit's
version; the API reports the commit's version; pip records the commit's version, imported
from the clone.

Isolation (a hard requirement on a maintainer's machine): every process gets an
environment built from scratch: HOME (and USERPROFILE, APPDATA, LOCALAPPDATA on
Windows), the temporary folder, PYTHONUSERBASE with PIP_USER=1, the pip cache,
CLAUDE_CONFIG_DIR and CODEX_HOME all point into one temporary folder; no AITEAM_*,
PYTHONPATH, CLAUDE_* or CODEX_* variable is inherited; PATH holds only Python, git and the
system folders (no node, no claude CLI). pip therefore installs into the temporary user
site, never into the interpreter's own site-packages, and the repository is only read
(``git bundle``). The API runs on a free local port named by AITEAM_API_URL, so nothing
falls back to port 8000, and is stopped by its pid. On macOS the whole run is enforced by
the kernel sandbox (``sandbox-exec``): a write anywhere outside the temporary folder, or
a connection to port 8000, fails; ``--no-sandbox`` turns that off. Before and after, the
run compares the interpreter's site-packages, the real Claude Code, OS and Codex folders
and ``git status`` of the repository, and fails if any changed.

``--autostart`` is for throwaway machines (CI runners, containers): the MCP server starts
the API itself, as it does for a user. It never touches port 8000 either: the check starts
another program on 8000, a listener that answers nothing and names nothing of the OS on its
command line, so the MCP server picks a free port, as it does when 8000 belongs to another
program; when 8000 is already taken the check refuses. The macOS sandbox then only confines
writes: the MCP server has to reach that listener.

    python3 scripts/check_install_lifecycle.py                 # HEAD against the previous release
    python3 scripts/check_install_lifecycle.py --old v1.16.0   # update from another release
    python3 scripts/check_install_lifecycle.py --keep          # keep the temporary folder

Standard library only. Exit 0 when every check passed, 1 otherwise, 2 when it could not run.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import queue
import shlex
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
WINDOWS = os.name == "nt"
CHAIN = ("hooks", "ai-team-os")
SANDBOXED = "AITEAM_LIFECYCLE_SANDBOXED"
FORBIDDEN_PORT = 8000
INSTALL_TIMEOUT = 1800
# One send_event call through the host's shell, this commit's hooks. On windows-latest the
# hooks that make no API call took 0.09-0.22s, while send_event took 1.80-1.95s as long as
# clients asked for "localhost": Windows tries ::1 first and a refused connection costs about
# 2s (docs/atomic-install-design.md §8 item 32); on Linux it took about 0.07s. The bound
# sits between: five times a hook that makes no call, half of one refused attempt.
SEND_EVENT_LIMIT = 1.0
# Each registered one is timed this often: v1.19.1 registers a single one, and one slow call is the machine's.
SEND_EVENT_CALLS = 9
# Inherited as they are: locale, terminal, proxies, and what Windows programs need to start.
PASSED = {"LANG", "LC_ALL", "LC_CTYPE", "TERM", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy",
          "https_proxy", "all_proxy", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "SYSTEMDRIVE",
          "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "PROGRAMDATA", "COMMONPROGRAMFILES",
          "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS", "USERNAME", "COMPUTERNAME"}
LOCAL = "127.0.0.1,localhost,::1"

# Run by the clone's own interpreter in the case's environment: what the commit expects to be installed.
PROBE = r"""
import importlib.metadata, importlib.util, json, sys
from pathlib import Path
checkout = Path(sys.argv[1])
spec = importlib.util.spec_from_file_location("_lifecycle_install", checkout / "install.py")
install = importlib.util.module_from_spec(spec)
spec.loader.exec_module(install)
hv, core = install._hook_versions(), install._hook_core()
config, chain = core.cc_config_dir(), core.cc_main_chain_dir()
settings = json.loads((config / "settings.json").read_text(encoding="utf-8"))
surface = install._surface_commands()
merged = hv.merge_registration(settings, surface, install._is_our_hook)[0]
status = hv.current(config, chain)
import aiteam
print(json.dumps({
    "surface": surface, "registration_exact": merged == settings, "expected_chain": install.hook_release(checkout).name,
    "chain": {"name": status.name, "previous": status.previous, "whole": status.whole,
              "problems": [str(note) for note in status.problems]},
    "version": install.source_version(checkout), "package_file": aiteam.__file__,
    "package_dist": importlib.metadata.version("ai-team-os"),
    "global_config": str(core.cc_global_config()), "data_dir": str(core.os_data_dir()),
}))
"""

# Holds a file open until stdin closes (Windows: an open file cannot be replaced; design L17).
HOLDER = r"""
import sys, time
with open(sys.argv[1], "rb"):
    print("held", flush=True)
    time.sleep(float(sys.argv[2]))
"""

# Another program's listener: completes connections, answers nothing, exits when stdin closes.
SILENT_LISTENER = r"""
import os, socket, sys, threading
guard = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
try:
    guard.bind(("127.0.0.1", int(sys.argv[1])))
except OSError as exc:
    print(ascii(exc), flush=True)
    sys.exit(1)
guard.listen(16)
threading.Thread(target=lambda: (sys.stdin.read(), os._exit(0)), daemon=True).start()
print("listening", flush=True)
while True:
    guard.accept()[0].close()
"""


class Results:
    def __init__(self) -> None:
        self.failed: list[str] = []
        self.passed = 0

    def check(self, label: str, ok: bool, detail: str = "") -> bool:
        say(f"  [{'PASS' if ok else 'FAIL'}] {label}")
        if not ok:
            self.failed.append(label)
            if detail:
                say(indent(detail, "         "))
        else:
            self.passed += 1
        return ok


def say(text: str = "") -> None:
    print(text, flush=True)


def indent(text: str, prefix: str = "  | ") -> str:
    return "\n".join(prefix + line for line in text.rstrip().splitlines())


def git(*args: str, cwd: Path | None = None, env: dict | None = None) -> str:
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True,
                          encoding="utf-8", errors="replace").stdout.strip()


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    if port == FORBIDDEN_PORT:
        raise RuntimeError("the system handed out port 8000")
    return port


def remove_tree(path: Path) -> None:
    """Delete a folder, read-only files included (git objects, Windows)."""
    def retry(function, target, *_args) -> None:
        os.chmod(target, 0o700)
        function(target)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:
        shutil.rmtree(path, onerror=retry)


def git_bash() -> str:
    """The shell Claude Code runs hook commands with on Windows: Git Bash of the Git for Windows on PATH."""
    configured = os.environ.get("CLAUDE_CODE_GIT_BASH_PATH")
    if configured:
        return configured
    found = shutil.which("git")
    if not found:
        raise RuntimeError("git is not on PATH; Claude Code on Windows needs Git for Windows")
    for root in Path(found).resolve().parents[:3]:
        if (root / "bin" / "bash.exe").is_file():
            return str(root / "bin" / "bash.exe")
    raise RuntimeError(f"no Git Bash near {found}")


# --------------------------------------------------------------------------- the guard


def _site_folders() -> list[Path]:
    import site
    import sysconfig
    folders = {Path(p) for p in site.getsitepackages()} | {Path(sysconfig.get_paths()["purelib"])}
    return sorted(folder for folder in folders if folder.is_dir())


def _real_install_surfaces() -> dict[str, object]:
    """What an install writes in the real Claude Code config folders, OS data folder and Codex home.

    Located by the path section of this tree's hook_core (the one place that spells them); only
    the parts an install writes are compared, since sessions rewrite the rest all the time.
    Empty when the check runs outside a checkout (a container: nothing real to protect).
    """
    path = ROOT / "src" / "aiteam" / "hooks" / "hook_core.py"
    if not path.is_file():
        return {}
    core = _load(path, "_lifecycle_hook_core")

    def part(file: Path, key: str | None = None) -> object:
        try:
            data = file.read_bytes()
            return json.loads(data).get(key) if key else hashlib.sha256(data).hexdigest()
        except (OSError, ValueError, AttributeError):
            return None

    configs = {core.cc_config_dir(), Path(os.path.expanduser(core.CC_DEFAULT_CONFIG_DIR))}
    files = {Path(os.path.expanduser(core.CC_DEFAULT_GLOBAL_CONFIG)): "mcpServers",
             core.cc_global_config(): "mcpServers", core.codex_home() / "config.toml": None,
             core.codex_home() / "hooks.json": None, core.resolve_data_dir().path / "installs.json": None}
    for config in configs:
        chain = config.joinpath(*CHAIN)
        files.update({config / "settings.json": "hooks", chain / "CURRENT": None, chain / core.CHAIN_OWNER_FILE: None})
    return {f"{file}{f' [{key}]' if key else ''}": part(file, key) for file, key in sorted(files.items())}


def snapshot(repo: Path) -> dict:
    """What must be the same afterwards: what site-packages holds, the real install surfaces, the repository."""
    state: dict[str, object] = _real_install_surfaces()
    for folder in _site_folders():
        state[f"site-packages {folder}"] = sorted(entry.name for entry in os.scandir(folder))
    if (repo / ".git").exists():
        state[f"git status {repo}"] = git("--no-optional-locks", "status", "--porcelain", "--untracked-files=all",
                                          cwd=repo)
    return state


def changed(before: dict, after: dict) -> list[str]:
    return [key for key in sorted(set(before) | set(after)) if before.get(key) != after.get(key)]


# --------------------------------------------------------------------------- the machine


class Machine:
    """One throwaway machine: a temporary root, a local origin with the commit and the old release."""

    def __init__(self, root: Path, *, autostart: bool) -> None:
        self.root = root
        self.autostart = autostart
        self.processes: list[subprocess.Popen] = []
        self.pids: list[int] = []
        self.pip_cache = root / "pip-cache"
        self.bin = root / "bin"
        self.bin.mkdir()
        self.path = self._path()
        self.shell = [git_bash(), "-c"] if WINDOWS else ["/bin/sh", "-c"]

    def _path(self) -> str:
        """Python, git and the system folders only (no node: the dashboard build is not part of this check)."""
        git_found = shutil.which("git")
        if git_found is None:
            raise RuntimeError("git is not on PATH")
        if WINDOWS:
            system = Path(os.environ.get("SYSTEMROOT", r"C:\Windows"))
            python = Path(sys.executable).parent
            return os.pathsep.join(map(str, (python, python / "Scripts", Path(git_found).parent, system / "System32",
                                             system, system / "System32" / "Wbem")))
        for name, target in (("python3", sys.executable), ("python", sys.executable), ("git", git_found)):
            (self.bin / name).symlink_to(target)
        return os.pathsep.join((str(self.bin), "/usr/bin", "/bin"))

    def stop_all(self) -> None:
        for process in self.processes:
            stop(process)
        for pid in self.pids:
            kill_pid(pid)


class Case:
    """One user's machine inside the throwaway one: a HOME, a config folder, a Codex home, a user site."""

    def __init__(self, machine: Machine, name: str) -> None:
        self.machine = machine
        self.name = name
        self.dir = machine.root / name
        self.home = self.dir / "home"
        self.config = self.dir / "claude-config"
        self.codex = self.dir / "codex-home"
        self.project = self.dir / "project"
        self.checkout = self.dir / "checkout"
        self.tmp = self.dir / "tmp"
        for folder in (self.home, self.config, self.project, self.tmp, self.codex):
            folder.mkdir(parents=True)
        self.api_port = free_port()
        self.env = self._env()

    def _env(self) -> dict[str, str]:
        env = {key: value for key, value in os.environ.items() if key.upper() in PASSED}
        no_proxy = ",".join(filter(None, (os.environ.get("NO_PROXY") or os.environ.get("no_proxy"), LOCAL)))
        env.update({
            "PATH": self.machine.path, "HOME": str(self.home), "PYTHONUSERBASE": str(self.dir / "userbase"),
            "PIP_USER": "1", "PIP_CACHE_DIR": str(self.machine.pip_cache), "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "PIP_NO_INPUT": "1", "CLAUDE_CONFIG_DIR": str(self.config), "CODEX_HOME": str(self.codex),
            "TMPDIR": str(self.tmp), "TEMP": str(self.tmp), "TMP": str(self.tmp), "NO_PROXY": no_proxy,
            "no_proxy": no_proxy, "GIT_TERMINAL_PROMPT": "0",
        })
        if WINDOWS:
            env.update({"USERPROFILE": str(self.home), "APPDATA": str(self.home / "AppData" / "Roaming"),
                        "LOCALAPPDATA": str(self.home / "AppData" / "Local")})
        if not self.machine.autostart:
            env["AITEAM_API_URL"] = f"http://127.0.0.1:{self.api_port}"
        return env

    def run(self, args: list[str], *, cwd: Path | None = None, timeout: float = INSTALL_TIMEOUT,
            stdin: bytes | None = None, env: dict | None = None, merged: bool = False) -> subprocess.CompletedProcess:
        return subprocess.run(args, cwd=cwd or self.dir, env=env or self.env, input=stdin, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT if merged else subprocess.PIPE, timeout=timeout)

    def installer(self, label: str, *args: str, console: bool = False) -> subprocess.CompletedProcess:
        """``python install.py <args>`` in the clone, its whole output printed.

        ``console``: output as a Windows console takes it (UTF-8) instead of through a pipe
        (the ANSI code page); only for a release whose installer stops in a pipe there.
        """
        say(f"  $ python install.py {' '.join(args)}".rstrip())
        env = dict(self.env, PYTHONIOENCODING="utf-8") if console and WINDOWS else None
        result = self.run([sys.executable, str(self.checkout / "install.py"), *args], cwd=self.checkout,
                          env=env, merged=True)
        say(indent(text(result.stdout)))
        RESULTS.check(f"{label}: install.py {' '.join(args)} exited 0".replace("  ", " "), result.returncode == 0,
                      f"exit code {result.returncode}")
        return result

    @property
    def chain(self) -> Path:
        return self.config.joinpath(*CHAIN)


def text(data: bytes | None) -> str:
    return (data or b"").decode("utf-8", errors="replace")


def stop(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=15)


def kill_pid(pid: int) -> None:
    try:
        if WINDOWS:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)
        else:
            os.kill(pid, 15)
    except OSError:
        pass


# --------------------------------------------------------------------------- the checks


def _answer(url: str, timeout: float, payload: dict | None = None):
    """The parsed answer to a GET, or to a POST of ``payload``, None for an empty one; past any proxy.
    Raises OSError or ValueError."""
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"} if body else {})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=timeout) as response:
        answered = response.read()
    return json.loads(answered) if answered else None


def http_json(url: str, timeout: float = 5) -> dict | None:
    try:
        return _answer(url, timeout)
    except (OSError, ValueError, HTTPException):
        return None


def probe(case: Case) -> dict | None:
    result = case.run([sys.executable, "-c", PROBE, str(case.checkout)], cwd=case.project, timeout=300)
    try:
        return json.loads(text(result.stdout).strip().splitlines()[-1])
    except (ValueError, IndexError):
        RESULTS.check("the commit's own installer code reads the installed state", False,
                      text(result.stdout)[-2000:] + text(result.stderr)[-3000:])
        return None


def check_registration(case: Case, facts: dict, label: str) -> list[tuple[str, str, dict]]:
    """settings.json against the commit's surface; returns (event, matcher, handler) of every OS hook."""
    settings = json.loads((case.config / "settings.json").read_text(encoding="utf-8"))
    hooks = settings.get("hooks") or {}
    expected = [(event, matcher, handler) for event, matcher, handlers in facts["surface"] for handler in handlers]
    present = [(event, group.get("matcher", ""), hook)
               for event, groups in hooks.items() for group in groups for hook in group.get("hooks", [])]
    missing = [entry for entry in expected if entry not in present]
    RESULTS.check(f"{label}: settings.json registers all {len(expected)} hooks of the commit's surface, "
                  f"and no other OS hook", not missing and facts["registration_exact"],
                  "missing: " + json.dumps(missing[:5]) if missing else "OS entries outside the surface")
    return expected


def check_chain(case: Case, facts: dict, label: str, want: str, scripts: set[str]) -> None:
    """CURRENT names ``want``, whose folder matches its manifest byte for byte; a stub under every registered entry."""
    problems = []
    pointer = case.chain / "CURRENT"
    name = pointer.read_text(encoding="ascii").strip() if pointer.is_file() else ""
    if name != want:
        problems.append(f"CURRENT names {name or 'nothing'}, expected {want}")
    folder = case.chain / "versions" / name
    try:
        manifest = json.loads((folder / ".manifest.json").read_text(encoding="utf-8"))
        files = manifest["files"]
    except (OSError, ValueError, KeyError) as exc:
        manifest, files = {}, {}
        problems.append(f"no readable manifest in {folder}: {exc}")
    if manifest and manifest.get("id") != name:
        problems.append(f"the manifest names {manifest.get('id')}")
    for file, digest in files.items():
        path = folder / file
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            problems.append(f"{path} does not match the manifest")
    stubs = set(manifest.get("entries", [])) | scripts
    problems += [f"no stub at {case.chain / entry}" for entry in sorted(stubs) if not (case.chain / entry).is_file()]
    chain = facts["chain"]
    if not chain["whole"] or chain["name"] != want:
        problems.append(f"hook_versions.current: {chain}")
    RESULTS.check(f"{label}: CURRENT -> {want}, whole by its manifest ({len(files)} files), "
                  f"{len(stubs)} entry stubs", not problems, "\n".join(problems[:10]))


def event_payload(event: str, matcher: str, case: Case) -> dict:
    """A representative stdin for ``event``, shaped like Claude Code's."""
    tools = matcher.split("|") if matcher and matcher != "*" else ["Bash"]
    tool = "Bash" if "Bash" in tools else tools[0]  # a plain command: no guard has a reason to stop it
    tool_input = {"command": "echo lifecycle"} if tool == "Bash" else {"name": "lifecycle", "content": "lifecycle"}
    payload = {"session_id": f"lifecycle-{case.name}", "transcript_path": str(case.project / "transcript.jsonl"),
               "cwd": str(case.project), "hook_event_name": event, "permission_mode": "default"}
    extra = {
        "SessionStart": {"source": matcher.split("|")[0] if matcher else "startup", "model": "default"},
        "SessionEnd": {"reason": "exit"},
        "UserPromptSubmit": {"prompt": "lifecycle check, 生命周期验收"},  # the host sends UTF-8, not ASCII
        "PreToolUse": {"tool_name": tool, "tool_input": tool_input, "tool_use_id": "toolu_lifecycle"},
        "PostToolUse": {"tool_name": tool, "tool_input": tool_input, "tool_use_id": "toolu_lifecycle",
                        "tool_response": {"stdout": "lifecycle 验收", "stderr": "", "interrupted": False}},
        "PostToolUseFailure": {"tool_name": tool, "tool_input": tool_input, "tool_use_id": "toolu_lifecycle",
                               "error": "exit code 1"},
        "PermissionDenied": {"tool_name": "Bash", "tool_input": {"command": "rm -rf build"}, "reason": "denied"},
        "Stop": {"stop_hook_active": False},
        "SubagentStart": {"agent_id": "agent-lifecycle", "agent_type": "general-purpose"},
        "SubagentStop": {"agent_id": "agent-lifecycle", "agent_type": "general-purpose", "stop_hook_active": False,
                         "agent_transcript_path": str(case.project / "agent.jsonl")},
        "PreCompact": {"trigger": "manual", "custom_instructions": ""},
        "PostCompact": {"trigger": "manual", "compact_summary": "lifecycle"},
        "TaskCreated": {"task_id": "1", "task_subject": "lifecycle"},
        "TaskCompleted": {"task_id": "1", "task_subject": "lifecycle"},
        "TeammateIdle": {"teammate_name": "lifecycle", "team_name": "lifecycle"},
        "WorktreeRemove": {"worktree_path": str(case.dir / "worktree")},
    }
    return {**payload, **extra.get(event, {})}


# Claude Code puts whatever comes back at these into the compaction or on the user's screen.
_ANSWERED_WITH_NOTHING = ("PreCompact", "PostCompact")


def _post(url: str, payload: dict, timeout: int) -> str:
    """What is wrong with the service's answer to a hook Claude Code posts; "" when it is a hook output."""
    try:
        answer = _answer(url, timeout, payload)
    except (OSError, ValueError) as exc:
        return str(exc)
    expected = type(None) if payload["hook_event_name"] in _ANSWERED_WITH_NOTHING else dict
    return "" if isinstance(answer, expected) else f"answered {answer!r}"


def post_hooks(case: Case, posted: list[tuple[str, str, dict]], label: str) -> None:
    """Every hook Claude Code posts itself, once, to the address it is registered with."""
    bad = [f"{event} to {handler['url']}: {problem}" for event, matcher, handler in posted
           if (problem := _post(handler["url"], event_payload(event, matcher, case), handler["timeout"]))]
    RESULTS.check(f"{label}: the service answers all {len(posted)} hooks Claude Code posts", bool(posted) and not bad,
                  "\n".join(bad))


def fire_hooks(case: Case, registered: list[tuple[str, str, dict]], label: str, *, timed: bool) -> None:
    """Every registered command through the host's shell, with its event on stdin.

    ``timed``: the hooks are this commit's, so send_event must also be quick (SEND_EVENT_LIMIT), the median
    of SEND_EVENT_CALLS calls each. Every other command runs once.
    """
    (case.project / "transcript.jsonl").write_text("", encoding="utf-8")
    env = dict(case.env, CLAUDE_PROJECT_DIR=str(case.project))
    bad, slow, sends = [], [], []
    calls = [entry for entry in registered
             for _ in range(SEND_EVENT_CALLS if timed and "send_event.py" in entry[2]["command"] else 1)]
    for event, matcher, handler in calls:
        command, timeout = handler["command"], handler["timeout"]
        payload = json.dumps(event_payload(event, matcher, case), ensure_ascii=False).encode("utf-8")
        started = time.monotonic()
        try:
            result = case.run([*case.machine.shell, command], cwd=case.project, stdin=payload, env=env,
                              timeout=max(60, timeout * 6))
            rc, err = result.returncode, text(result.stderr)
        except subprocess.TimeoutExpired:
            rc, err = "timeout", ""
        took = time.monotonic() - started
        words = shlex.split(command.replace("\\", "/"))
        name = " ".join((f"{event}[{matcher}]" if matcher else event, words[1].rsplit("/", 1)[-1], *words[2:]))
        if rc != 0 or "Traceback" in err:
            bad.append(f"{name}: exit {rc} after {took:.1f}s\n{err[-1500:]}")
        elif took > timeout:
            slow.append(f"{name}: {took:.1f}s against its {timeout}s timeout")
        if words[1].rsplit("/", 1)[-1] == "send_event.py":
            sends.append(took)
        say(f"    {'ok ' if rc == 0 and 'Traceback' not in err else 'BAD'} {took:5.2f}s/{timeout}s {name}")
    RESULTS.check(f"{label}: all {len(registered)} registered hook commands exit 0 without a traceback",
                  not bad, "\n".join(bad))
    if timed:
        median = statistics.median(sends) if sends else float("inf")
        RESULTS.check(f"{label}: send_event takes {median:.2f}s a call (median of {len(sends)}), "
                      f"under {SEND_EVENT_LIMIT}s", median < SEND_EVENT_LIMIT,
                      "each call: " + ", ".join(f"{took:.2f}s" for took in sends))
    if slow:
        say(indent("\n".join(slow), "  [WARN] "))


class Mcp:
    """The MCP server started from the registered command, spoken to over stdio."""

    def __init__(self, case: Case, entry: dict) -> None:
        env = dict(case.env, **(entry.get("env") or {}))
        with open(case.dir / "mcp-stderr.log", "wb") as log:
            self.process = subprocess.Popen([entry["command"], *entry.get("args", [])],
                                            cwd=entry.get("cwd") or case.project, env=env, stdin=subprocess.PIPE,
                                            stdout=subprocess.PIPE, stderr=log, encoding="utf-8", errors="replace")
        case.machine.processes.append(self.process)
        self.lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in self.process.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def call(self, ident: int | None, method: str, params: dict | None = None, timeout: float = 180) -> dict | None:
        message = {"jsonrpc": "2.0", "method": method, **({"id": ident} if ident is not None else {}),
                   **({"params": params} if params is not None else {})}
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()
        deadline = time.monotonic() + timeout
        while ident is not None:
            line = self.lines.get(timeout=max(0.1, deadline - time.monotonic()))
            if line is None:
                raise RuntimeError("the MCP server exited")
            try:
                data = json.loads(line)
            except ValueError:
                continue
            if data.get("id") == ident:
                return data
        return None

    def close(self) -> None:
        try:
            self.process.stdin.close()
        except OSError:
            pass
        stop(self.process)


def check_mcp(case: Case, facts: dict, label: str) -> None:
    """Start the server as Claude Code would from the global config file, list tools, call os_health_check."""
    config = json.loads(Path(facts["global_config"]).read_text(encoding="utf-8"))
    entry = (config.get("mcpServers") or {}).get("ai-team-os")
    if not RESULTS.check(f"{label}: the global config file registers ai-team-os", isinstance(entry, dict)):
        return
    say(f"    MCP command: {json.dumps(entry)}")
    server = Mcp(case, entry)
    try:
        init = server.call(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                             "clientInfo": {"name": "lifecycle-check", "version": "0"}})
        server.call(None, "notifications/initialized")
        tools = server.call(2, "tools/list")["result"]["tools"]
        health = server.call(3, "tools/call", {"name": "os_health_check", "arguments": {}})
        version = init["result"]["serverInfo"]["version"]
        failed = health.get("error") or health.get("result", {}).get("isError")
        RESULTS.check(f"{label}: MCP server {version} lists {len(tools)} tools; os_health_check answers",
                      version == facts["version"] and len(tools) > 0 and not failed,
                      f"expected version {facts['version']}; health: {json.dumps(health)[:1500]}")
    except (RuntimeError, queue.Empty, KeyError, TypeError) as exc:
        RESULTS.check(f"{label}: MCP server answers", False,
                      f"{type(exc).__name__}: {exc}\n{text((case.dir / 'mcp-stderr.log').read_bytes())[-3000:]}")
    finally:
        server.close()


def _load(path: Path, name: str):
    """A standard-library module of the clone, by path (the check itself imports nothing of the package)."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def start_api(case: Case) -> subprocess.Popen | None:
    """The API the way the MCP server starts it (the commit's own session scrubber), on the case's free port."""
    session_env = _load(case.checkout / "src" / "aiteam" / "session_env.py", "_lifecycle_session_env")
    with open(case.dir / "api-stderr.log", "ab") as log:
        process = subprocess.Popen([sys.executable, "-m", "uvicorn", "aiteam.api.app:create_app", "--host",
                                    "127.0.0.1", "--port", str(case.api_port), "--factory"], cwd=case.project,
                                   env=session_env.scrub_session_env(case.env), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=log)
    case.machine.processes.append(process)
    for _ in range(240):
        if http_json(f"http://127.0.0.1:{case.api_port}/api/health", timeout=2):
            return process
        if process.poll() is not None:
            break
        time.sleep(0.5)
    RESULTS.check("API started", False, text((case.dir / "api-stderr.log").read_bytes())[-3000:])
    stop(process)
    return None


def check_api(case: Case, facts: dict, label: str) -> int:
    """The port the commit's API answers on."""
    port = case.api_port
    if case.machine.autostart:
        data = Path(facts["data_dir"])
        try:
            port = int((data / "api_port.txt").read_text().strip())
            pid = int((case.tmp / "aiteam-api.pid").read_text().strip())
            case.machine.pids.append(pid)
        except (OSError, ValueError) as exc:
            try:  # what the MCP server says it did
                said = (data / "mcp-debug.log").read_text(encoding="utf-8", errors="replace").splitlines()[-15:]
            except OSError as missing:
                said = [str(missing)]
            RESULTS.check(f"{label}: the MCP server started the API and recorded it", False,
                          "\n".join([str(exc), "mcp-debug.log:", *said]))
            return port
    health = http_json(f"http://127.0.0.1:{port}/api/health") or {}
    RESULTS.check(f"{label}: the API on port {port} reports {health.get('version')}",
                  health.get("version") == facts["version"] and port != FORBIDDEN_PORT, json.dumps(health))
    return port


def check_package(facts: dict, case: Case, label: str) -> None:
    location = Path(facts["package_file"]).resolve()
    RESULTS.check(f"{label}: aiteam {facts['package_dist']} imports from the clone ({location.parent})",
                  location.is_relative_to((case.checkout / "src").resolve())
                  and facts["package_dist"] == facts["version"])


def verify(case: Case, label: str, *, chain_name: str | None = None) -> None:
    """Everything a user gets after one path; ``chain_name`` set: a rollback, hooks only."""
    api = None if case.machine.autostart else start_api(case)
    try:
        facts = probe(case)
        if facts is None:
            return
        registered = check_registration(case, facts, label)
        processes = [entry for entry in registered if entry[2]["type"] == "command"]
        scripts = {shlex.split(handler["command"].replace("\\", "/"))[1].rsplit("/", 1)[-1]
                   for _event, _matcher, handler in processes}
        check_chain(case, facts, label, chain_name or facts["expected_chain"], scripts)
        posted = [entry for entry in registered if entry[2]["type"] == "http"]
        if chain_name is None:
            check_package(facts, case, label)
            check_mcp(case, facts, label)
            port = check_api(case, facts, label)
            if any(urlsplit(handler["url"]).port != port for _event, _matcher, handler in posted):
                # Another program holds the address the installer registered, so the MCP server started the
                # service elsewhere: the session-start notice has the user run the installer again.
                case.installer(f"{label}, now that the service runs on port {port}", "--update")
                facts = probe(case) or facts
                posted = [entry for entry in check_registration(case, facts, label) if entry[2]["type"] == "http"]
        fire_hooks(case, processes, label, timed=chain_name is None)
        post_hooks(case, posted, label)
    finally:
        if api is not None:
            stop(api)


# --------------------------------------------------------------------------- the paths


def clone(case: Case, origin: Path) -> None:
    git("clone", "-q", str(origin), str(case.checkout), env=case.env)


def fresh(machine: Machine, origin: Path) -> None:
    say("\n== fresh install of the commit")
    case = Case(machine, "fresh")
    clone(case, origin)
    if case.installer("fresh").returncode == 0:
        verify(case, "fresh")


def update_and_rollback(machine: Machine, origin: Path, old: str, sha: str) -> None:
    say(f"\n== update: {old} installed by its own installer, then its own updater pulls the commit")
    case = Case(machine, "update")
    clone(case, origin)
    git("reset", "-q", "--hard", old, cwd=case.checkout, env=case.env)
    # v1.17.1's installer prints Chinese through the ANSI code page and stops in a pipe on
    # Windows: its Windows users ran it in a console. Its update runs through the pipe: the
    # installer it pulls switches the output to UTF-8 before it prints anything new.
    if case.installer(f"{old} install", console=True).returncode != 0:
        return
    case.installer(f"update from {old}", "--update")
    head = git("rev-parse", "HEAD", cwd=case.checkout, env=case.env)
    if not RESULTS.check(f"update from {old}: the clone is at the commit", head == sha, f"HEAD {head}"):
        return
    verify(case, f"update from {old}")

    say("\n== rollback while another process holds CURRENT open, then update back")
    owner = json.loads((case.chain / ".chain-owner.json").read_text(encoding="utf-8"))
    before = (case.chain / "CURRENT").read_text(encoding="ascii").strip()
    holder = subprocess.Popen([sys.executable, "-c", HOLDER, str(case.chain / "CURRENT"), "1.5"], env=case.env,
                              stdout=subprocess.PIPE, text=True)
    machine.processes.append(holder)
    holder.stdout.readline()
    case.installer("rollback", "--rollback")
    holder.wait(timeout=30)
    after = (case.chain / "CURRENT").read_text(encoding="ascii").strip()
    RESULTS.check(f"rollback: CURRENT {before} -> {after}, the recorded previous version",
                  after == owner.get("previous") and after != before, json.dumps(owner))
    verify(case, "rollback", chain_name=after)
    case.installer("back to the commit", "--update")
    verify(case, "back to the commit")


# --------------------------------------------------------------------------- main


def make_origin(machine: Machine, repo: Path, ref: str, old: str) -> tuple[Path, str]:
    """A bare origin whose master is ``ref``, with the ``old`` tag: what a user's clone pulls from."""
    bundle = machine.root / "repo.bundle"
    if repo.is_file():
        bundle = repo
    else:
        git("bundle", "create", str(bundle), ref, old, cwd=repo)
    origin = machine.root / "origin.git"
    git("init", "-q", "--bare", str(origin))
    git("-C", str(origin), "fetch", "-q", str(bundle), f"{ref}:refs/heads/master", f"{old}:refs/tags/{old}")
    git("-C", str(origin), "symbolic-ref", "HEAD", "refs/heads/master")
    return origin, git("-C", str(origin), "rev-parse", "master")


def sandboxed(argv: list[str], root: Path, *, autostart: bool) -> list[str]:
    """macOS: run this check under a kernel sandbox that allows writes only below ``root`` and never port 8000.

    With ``autostart`` the check's stand-in holds 8000, and the MCP server must see it taken
    (a refused connection reads as a free port): the sandbox leaves connections alone.
    """
    profile = (f'(version 1)(allow default)(deny file-write* (subpath "/"))'
               f'(allow file-write* (subpath "{root}") (subpath "/dev"))')
    if not autostart:
        profile += f'(deny network-outbound (remote ip "localhost:{FORBIDDEN_PORT}"))'
    return ["sandbox-exec", "-p", profile, *argv]


def hold_forbidden_port(port: int = FORBIDDEN_PORT) -> subprocess.Popen:
    """--autostart: another program answers nothing on 8000, so the MCP server takes a free port.

    A process of its own, its command line naming nothing of the OS: the MCP server starts
    nothing beside a silent listener that may be its own API (docs/shared-local-service-design.md
    4.4), and on macOS the check's own command line carries its aiteam-lifecycle-* folder.
    Refuses when the port is taken.
    """
    process = subprocess.Popen([sys.executable, "-c", SILENT_LISTENER, str(port)], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, encoding="ascii", errors="replace")
    said = process.stdout.readline().strip()
    if said != "listening":
        stop(process)
        raise RuntimeError(f"--autostart needs port {port} free (it holds it so the API never runs there): {said}")
    return process


RESULTS = Results()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", type=Path, default=ROOT, help="repository or git bundle to read (default: this one)")
    parser.add_argument("--ref", default="HEAD", help="ref of the commit to check (default: HEAD)")
    parser.add_argument("--old", default=None, help="release to update from (default: the latest tag before --ref)")
    parser.add_argument("--autostart", action="store_true",
                        help="throwaway machines only: let the MCP server start the API (port 8000 held by the check)")
    parser.add_argument("--keep", action="store_true", help="keep the temporary folder")
    parser.add_argument("--no-sandbox", action="store_true", help="macOS: run without the kernel sandbox")
    parser.add_argument("--workdir", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    repo = args.repo.resolve()
    old = args.old or git("describe", "--tags", "--abbrev=0", f"{args.ref}^", cwd=repo)

    if sys.platform == "darwin" and not args.no_sandbox and not os.environ.get(SANDBOXED):
        root = Path(tempfile.mkdtemp(prefix="aiteam-lifecycle-")).resolve()
        argv = [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:], "--workdir", str(root), "--old", old]
        try:
            return subprocess.run(sandboxed(argv, root, autostart=args.autostart), env={**os.environ, SANDBOXED: "1",
                                                              "TMPDIR": str(root)}).returncode
        finally:
            if not args.keep:
                remove_tree(root)

    root = args.workdir or Path(tempfile.mkdtemp(prefix="aiteam-lifecycle-")).resolve()
    say(f"Install lifecycle check on {sys.platform}, Python {sys.version.split()[0]} ({sys.executable})")
    say(f"  repository {repo}, commit {args.ref}, update from {old}; temporary folder {root}")
    isolation = ("environment only" if not os.environ.get(SANDBOXED)
                 else "kernel sandbox: writes only below the temporary folder"
                 + ("" if args.autostart else ", port 8000 closed"))
    api = ("started by the MCP server, port 8000 held by this check" if args.autostart
           else "on a free port named by AITEAM_API_URL")
    say(f"  isolation: {isolation}; API {api}")
    before = snapshot(repo)
    guard = hold_forbidden_port() if args.autostart else None
    machine = Machine(root, autostart=args.autostart)
    try:
        origin, sha = make_origin(machine, repo, args.ref, old)
        say(f"  commit {sha}")
        fresh(machine, origin)
        update_and_rollback(machine, origin, old, sha)
    except (RuntimeError, subprocess.SubprocessError, OSError) as exc:
        RESULTS.check("the check ran to the end", False, f"{type(exc).__name__}: {exc}")
    finally:
        machine.stop_all()
        if guard is not None:
            stop(guard)
    moved = changed(before, snapshot(repo))
    RESULTS.check("nothing outside the temporary folder changed (site-packages, real install surfaces, repository)",
                  not moved, "\n".join(moved))
    if not args.keep and args.workdir is None:
        remove_tree(root)
    elif args.keep:
        say(f"  kept {root}")
    say(f"\n== result: {RESULTS.passed} passed, {len(RESULTS.failed)} failed")
    for label in RESULTS.failed:
        say(f"  FAIL {label}")
    return 0 if not RESULTS.failed else 1


if __name__ == "__main__":
    sys.exit(main())

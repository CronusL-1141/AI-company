"""A throwaway machine for the real installers and hooks: temp HOME, config folders and Codex home.

Every installer, updater and hook runs here as its own process, the way the user
starts it. Nothing reaches the real HOME, any real Claude Code config folder, the
real Codex home or port 8000: the environment is built from scratch, the API URL
names a closed local port, a fake ``claude`` CLI that always fails comes first on
PATH (so the installer writes the global config file itself), and the release
check is answered from a cache inside the box. The installers run from a copy of
this tree inside the box (``Box.checkout``): an installer writes into the checkout it
runs from (the project-level ``.mcp.json`` fallback), and the source tree is only read.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

from aiteam.hooks import http_hooks

ROOT = Path(__file__).resolve().parents[2]
FAKE_CLAUDE = f"#!{sys.executable}\nimport sys\nsys.exit(1)\n"
# Runs a hook script as Python runs a script (sys.path[0] = its folder, __main__) and, at exit,
# writes every loaded module file under PROBE_UNDER to PROBE_OUT: which version a process ran.
PROBE = """
import atexit, json, os, runpy, sys
out, under = os.environ["PROBE_OUT"], os.path.realpath(os.environ["PROBE_UNDER"])
def dump():
    files = sorted({os.path.realpath(m.__file__) for m in list(sys.modules.values())
                    if getattr(m, "__file__", None) and os.path.realpath(m.__file__).startswith(under)})
    with open(out, "w") as stream:
        json.dump(files, stream)
atexit.register(dump)
script = sys.argv[1]
sys.argv = sys.argv[1:]
sys.path[0] = os.path.dirname(script)
runpy.run_path(script, run_name="__main__")
"""
# What install.py --update --offline reads from a checkout (no git, no package needed).
CHECKOUT_PARTS = ("install.py", "pyproject.toml", "scripts/update.py", "scripts/codex_adapter.py",
                  "src/aiteam/__init__.py",
                  "src/aiteam/hooks", "src/aiteam/services/agent_template_ledger.py", "plugin/hooks",
                  "plugin/agents", "plugin/agent-templates", "plugin/config", "plugin/skills", "plugin/commands",
                  "plugin/loop.md", "plugin/harness/codex")


def archive(revision: str, destination: Path, *paths: str) -> Path:
    """The tree of ``revision`` of this repository (git archive), extracted at ``destination``;
    only ``paths`` of it when given."""
    destination.mkdir(parents=True)
    data = subprocess.run(["git", "-C", str(ROOT), "archive", revision, *paths],
                          capture_output=True, check=True).stdout
    subprocess.run(["tar", "-x", "-C", str(destination)], input=data, check=True)
    return destination


def checkout_copy(destination: Path, *, version: str = "", marker: str = "") -> Path:
    """A copy of this working tree's install surface; ``marker`` is appended to its hook_core (a new version)."""
    for part in CHECKOUT_PARTS:
        source, target = ROOT / part, destination / part
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copy2(source, target)
    if version:
        init = destination / "src" / "aiteam" / "__init__.py"
        text = init.read_text(encoding="utf-8")
        old = next(line for line in text.splitlines() if line.startswith("__version__"))
        init.write_text(text.replace(old, f'__version__ = "{version}"'), encoding="utf-8")
    if marker:
        for folder in ("plugin/hooks", "src/aiteam/hooks", "plugin/harness/codex/hooks"):
            core = destination / folder / "hook_core.py"
            core.write_text(core.read_text(encoding="utf-8") + f"\n# {marker}\n", encoding="utf-8")
    return destination


_PASSED = ("PATH", "TMPDIR", "SYSTEMROOT", "LC_ALL", "LANG")


def closed_port() -> int:
    """A local port nothing listens on (bound and released at once)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def service_took_over(event: str, command: str) -> bool:
    """Whether the service now does what this process hook of an earlier release did, on the event it is posted."""
    posted = {name for name, _matcher, _timeout in http_hooks.HTTP_HOOKS}
    return "/ai-team-os/" in command and event in posted and (
        event in ("PreToolUse", "PostToolUse") or Box.script_of(command).endswith("send_event.py"))


class Box:
    """One isolated HOME; ``config(name)`` gives a Claude Code config folder inside it."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self._checkout: Path | None = None
        self.home = tmp / "home"
        self.home.mkdir()
        self.bin = tmp / "bin"
        self.bin.mkdir()
        (self.bin / "claude").write_text(FAKE_CLAUDE, encoding="utf-8")
        (self.bin / "claude").chmod(0o755)
        cache = tmp / "cache" / "ai-team-os"
        cache.mkdir(parents=True)
        now = time.time()
        (cache / "release-check.json").write_text(json.dumps({
            "source": "https://api.github.com/repos/CronusL-1141/AI-company/releases/latest",
            "version": "0.0.1", "tag": "v0.0.1", "checked_at": now, "attempted_at": now}), encoding="utf-8")
        env = {key: os.environ[key] for key in _PASSED if key in os.environ}
        env.update({
            "HOME": str(self.home), "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "AITEAM_API_URL": f"http://127.0.0.1:{closed_port()}", "XDG_CACHE_HOME": str(tmp / "cache"),
            "XDG_STATE_HOME": str(tmp / "state"), "CODEX_HOME": str(tmp / "codex"),
            "NO_PROXY": "127.0.0.1,localhost", "TMPDIR": str(tmp),
            # The installers run from this tree: it is only read, never compiled into.
            "PYTHONDONTWRITEBYTECODE": "1",
            # No wait for sessions to reload settings.json (the lifetime rule's tests set their own).
            "AITEAM_HOOK_SETTLE_SECONDS": "0",
        })
        self.env = env

    @property
    def checkout(self) -> Path:
        """This tree's install surface copied into the box once: what the installers run from by default."""
        if self._checkout is None:
            self._checkout = checkout_copy(self.tmp / "checkout")
        return self._checkout

    @property
    def default_config(self) -> Path:
        return self.home / ".claude"

    def config(self, name: str = ".claude") -> Path:
        folder = self.home / name
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def env_for(self, config: Path | None = None, **extra: str) -> dict[str, str]:
        """The environment of a session of ``config`` (the default folder runs without CLAUDE_CONFIG_DIR)."""
        env = dict(self.env, **extra)
        if config is not None and config != self.default_config:
            env["CLAUDE_CONFIG_DIR"] = str(config)
        return env

    def run(self, args: list[str], *, config: Path | None = None, cwd: Path | None = None,
            stdin: str = "", timeout: float = 300, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(args, input=stdin, text=True, capture_output=True, env=self.env_for(config, **extra),
                              cwd=cwd or self.tmp, timeout=timeout)

    def update(self, *args: str, checkout: Path | None = None, config: Path | None = None,
               **extra: str) -> subprocess.CompletedProcess[str]:
        """``install.py --update --offline`` of ``checkout`` (no pull, no package install), as the user runs it.

        ``checkout`` defaults to the box's own copy (``checkout``), never this source tree.
        """
        return self.run([sys.executable, str((checkout or self.checkout) / "install.py"), "--update", "--offline",
                         *args], config=config, **extra)

    def install_into(self, config: Path, *, checkout: Path | None = None) -> subprocess.CompletedProcess[str]:
        """Install (or update) one config folder from ``checkout`` (the box's copy by default)."""
        return self.update("--config-dir", str(config), checkout=checkout)

    @staticmethod
    def settings(config: Path) -> dict:
        return json.loads((config / "settings.json").read_text(encoding="utf-8"))

    def registered(self, config: Path) -> list[tuple[str, str]]:
        """(event, command) of every hook settings.json registers that runs a process."""
        return [(event, hook["command"]) for event, hook in self._hooks(config) if hook["type"] == "command"]

    def posted(self, config: Path) -> list[tuple[str, str]]:
        """(event, url) of every hook Claude Code posts itself."""
        return [(event, hook["url"]) for event, hook in self._hooks(config) if hook["type"] == "http"]

    def _hooks(self, config: Path) -> list[tuple[str, dict]]:
        hooks = self.settings(config).get("hooks", {})
        return [(event, hook) for event, groups in hooks.items() for group in groups for hook in group.get("hooks", [])]

    def fire(self, command: str, event: str, config: Path, *, timeout: float = 60,
             **extra: str) -> subprocess.CompletedProcess[str]:
        """Run one registered command the way Claude Code does (``sh -c``) with a minimal payload."""
        payload = {"session_id": "box-session", "hook_event_name": event, "cwd": str(self.tmp),
                   "transcript_path": str(self.tmp / "missing.jsonl"), "source": "startup",
                   "tool_name": "Read", "tool_input": {"file_path": str(self.tmp / "x")}, "prompt": "hi"}
        return subprocess.run(["/bin/sh", "-c", command], input=json.dumps(payload), text=True, capture_output=True,
                              env=self.env_for(config, **extra), cwd=self.tmp, timeout=timeout)

    @staticmethod
    def script_of(command: str) -> str:
        """The script path a registered command runs (``${CLAUDE_CONFIG_DIR:-...}`` left unexpanded)."""
        return next(token for token in shlex.split(command) if token.endswith(".py"))

    def probe(self, command: str, event: str, config: Path, out: Path, *, timeout: float = 60,
              **extra: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        """Run a registered command through PROBE: (the finished process, the module files it loaded from the chain)."""
        tokens = shlex.split(command)
        index = next(i for i, token in enumerate(tokens) if token.endswith(".py"))
        script = tokens[index].replace("${CLAUDE_CONFIG_DIR:-$HOME/.claude}", str(config))
        chain = Path(script).parent
        probe = self.tmp / "probe.py"
        if not probe.exists():
            probe.write_text(PROBE, encoding="utf-8")
        payload = {"session_id": "box-session", "hook_event_name": event, "cwd": str(self.tmp),
                   "transcript_path": str(self.tmp / "missing.jsonl"), "source": "startup",
                   "tool_name": "Read", "tool_input": {"file_path": str(self.tmp / "x")}, "prompt": "hi"}
        result = subprocess.run([sys.executable, str(probe), script, *tokens[index + 1:]], input=json.dumps(payload),
                                text=True, capture_output=True, cwd=self.tmp, timeout=timeout,
                                env=self.env_for(config, PROBE_OUT=str(out), PROBE_UNDER=str(chain), **extra))
        loaded = json.loads(out.read_text(encoding="utf-8")) if out.exists() else []
        return result, loaded

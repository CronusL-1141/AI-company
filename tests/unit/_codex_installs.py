"""Every Codex CLI install location moved under a scratch folder (aiteam.executables.find_codex),
and a fake ``codex`` that only records how it was run.

The real /Applications, PATH and Codex home are never read by a test that uses it,
and no test runs a real ``codex``: no real thread is ever queued into.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

from aiteam import executables

# Every location find_codex looks at, in its lookup order.
LOOKUP_ORDER = ("system_new", "user_new", "system_old", "user_old", "standalone", "path", "path_extra")


def make_executable(path: Path, mode: int = 0o755) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(mode)
    return path


def codex_installs(monkeypatch, tmp_path: Path) -> SimpleNamespace:
    """``home`` (the Codex home to look in) and ``locations`` by name, all empty, on macOS."""
    monkeypatch.delenv(executables.CODEX_ENV, raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")
    system_apps, user_apps = tmp_path / "Applications", tmp_path / "user" / "Applications"
    monkeypatch.setattr(executables, "CODEX_APPLICATION_DIRS", (str(system_apps), str(user_apps)))
    monkeypatch.setattr(executables, "PATH_EXTRA_DIRS", (str(tmp_path / "extra"),))
    monkeypatch.setenv("PATH", str(tmp_path / "path"))
    resources = "ChatGPT.app/Contents/Resources"
    return SimpleNamespace(home=tmp_path / "codex-home", locations={
        "system_new": system_apps / resources / "codex-cli/bin/codex",
        "user_new": user_apps / resources / "codex-cli/bin/codex",
        "system_old": system_apps / resources / "codex",
        "user_old": user_apps / resources / "codex",
        "standalone": tmp_path / "codex-home/packages/standalone/current/bin/codex",
        "path": tmp_path / "path/codex",
        "path_extra": tmp_path / "extra/codex",
    })


def recording_codex(folder: Path, *, exit_code: int = 0, stderr: str = "") -> Path:
    """A codex that records what it was run with into calls.jsonl beside it."""
    folder.mkdir(parents=True, exist_ok=True)
    script = folder / "codex"
    script.write_text(
        f"#!{sys.executable} -I\n"
        "import json, os, sys\n"
        "record = {'argv': sys.argv[1:], 'stdin': sys.stdin.read(), 'cwd': os.getcwd(),\n"
        "          'codex_home': os.environ.get('CODEX_HOME'), 'env': sorted(os.environ)}\n"
        f"with open({str(folder / 'calls.jsonl')!r}, 'a') as calls:\n"
        "    calls.write(json.dumps(record) + '\\n')\n"
        f"sys.stderr.write({stderr!r})\n"
        f"sys.exit({exit_code})\n",
    )
    script.chmod(0o755)
    return script


def recorded_calls(folder: Path) -> list[dict]:
    path = folder / "calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

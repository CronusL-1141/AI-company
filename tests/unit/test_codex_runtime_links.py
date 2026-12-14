"""The runtime folder and configure follow the one link rule (docs/atomic-install-design.md D9).

The managed root (the Codex home, or a runtime folder the user chose outside it) may
itself be a link: it is resolved once and used. A link at any level below it is the
user's own arrangement: refused, naming that level and where it points, and nothing
is written there. Driven through the command line the Codex helper runs.
"""
import importlib.util
import json
import os
import socket
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/codex_runtime.py"
HELPER = ROOT / "src/aiteam/mcp/http_headers.py"
spec = importlib.util.spec_from_file_location("codex_runtime_links", SCRIPT)
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)

CONFIG = '''model = "existing-model"
[mcp_servers.ai-team-os]
url = "http://127.0.0.1:{port}/mcp/"
[mcp_servers.other]
command = "leave-alone"
'''


@pytest.fixture
def port():
    """A local port nothing listens on, so a readiness probe is refused at once."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def write_config(folder: Path, port: int) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "config.toml"
    path.write_text(CONFIG.format(port=port))
    return path


def cli(tmp_path: Path, codex_home: Path, command: str, runtime_dir: Path, port: int,
        *extra: str) -> subprocess.CompletedProcess:
    """The runtime as the Codex helper runs it: CODEX_HOME from the environment, no --codex-home."""
    env = dict(os.environ, HOME=str(tmp_path), CODEX_HOME=str(codex_home))
    return subprocess.run([sys.executable, str(SCRIPT), command, "--api-url", f"http://127.0.0.1:{port}",
                           "--runtime-dir", str(runtime_dir), *extra],
                          env=env, capture_output=True, text=True, timeout=30)


def files(folder: Path) -> dict[str, bytes]:
    return {str(path.relative_to(folder)): path.read_bytes() for path in folder.rglob("*") if path.is_file()}


def test_codex_home_that_is_a_link_is_used_through_it(tmp_path, port):
    """The home kept elsewhere (a dotfiles checkout): configure lands in the folder it points to."""
    real = tmp_path / "dotfiles/codex"
    config = write_config(real, port)
    home = tmp_path / ".codex"
    home.symlink_to(real)
    result = cli(tmp_path, home, "configure", home / "ai-team-os/runtime", port)
    assert result.returncode == 0, result.stderr
    assert home.is_symlink() and config.is_file() and not config.is_symlink()
    server = tomllib.loads(config.read_text())["mcp_servers"]["ai-team-os"]
    # The recorded command keeps the user's path; the link is theirs to repoint.
    assert f"--runtime-dir {home / 'ai-team-os/runtime'}" in server["http_headers_helper"]
    assert server["startup_timeout_sec"] == 45
    assert (real / "bin/aiteam-http-headers.py").read_bytes() == HELPER.read_bytes()
    folder = real / "ai-team-os/runtime"
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert (folder / "runtime.lock").is_file()
    status = cli(tmp_path, home, "status", home / "ai-team-os/runtime", port)
    assert status.returncode == 0, status.stderr
    assert json.loads(status.stdout)["api_owned"] is False


def test_runtime_folder_chosen_outside_the_home_may_itself_be_a_link(tmp_path, port):
    home = tmp_path / ".codex"
    write_config(home, port)
    store = tmp_path / "store"
    store.mkdir()
    chosen = tmp_path / "chosen-runtime"
    chosen.symlink_to(store)
    result = cli(tmp_path, home, "status", chosen, port)
    assert result.returncode == 0, result.stderr
    assert list(store.iterdir()) == []
    result = cli(tmp_path, home, "configure", chosen, port)
    assert result.returncode == 0, result.stderr
    assert chosen.is_symlink() and (store / "runtime.lock").is_file()


@pytest.mark.parametrize("command", ["configure", "status"])
def test_link_below_the_home_is_refused_and_named(tmp_path, port, command):
    home = tmp_path / ".codex"
    config = write_config(home, port)
    original = config.read_bytes()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (home / "ai-team-os").symlink_to(elsewhere)
    result = cli(tmp_path, home, command, home / "ai-team-os/runtime", port)
    assert result.returncode == 1
    assert f"{home / 'ai-team-os'} -> {elsewhere}" in result.stderr, result.stderr
    assert list(elsewhere.iterdir()) == []
    assert config.read_bytes() == original and not (home / "bin").exists()


@pytest.mark.parametrize("name", ["runtime.lock", "api.json", "api.log"])
def test_runtime_file_that_is_a_link_is_refused_and_named(tmp_path, port, name):
    folder = tmp_path / ".codex/ai-team-os/runtime"
    folder.mkdir(parents=True)
    target = tmp_path / "elsewhere.txt"
    target.write_text("user's own")
    (folder / name).symlink_to(target)
    result = cli(tmp_path, tmp_path / ".codex", "status", folder, port)
    assert result.returncode == 1
    assert f"{folder / name} -> {target}" in result.stderr, result.stderr
    assert target.read_text() == "user's own"


def test_root_is_resolved_once_and_every_write_stays_in_that_folder(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    home = tmp_path / ".codex"
    home.symlink_to(first)
    pinned = runtime.directory(home / "ai-team-os/runtime", home, create=True)
    home.unlink()
    home.symlink_to(second)  # pointed elsewhere after the folder was judged
    with runtime.lock(pinned, deadline=0):
        runtime.save(pinned / "api.json", {"pid": 1})
    assert files(first) == {"ai-team-os/runtime/runtime.lock": b"", "ai-team-os/runtime/api.json": b'{"pid": 1}'}
    assert stat.S_IMODE((first / "ai-team-os/runtime/api.json").stat().st_mode) == 0o600
    assert files(second) == {}


def test_linked_config_is_not_written_and_the_keys_to_set_by_hand_are_printed(tmp_path, port):
    home = tmp_path / ".codex"
    home.mkdir()
    shared = write_config(tmp_path / "dotfiles", port)
    (home / "config.toml").symlink_to(shared)
    result = cli(tmp_path, home, "configure", home / "ai-team-os/runtime", port)
    assert result.returncode == 1
    assert f"{home / 'config.toml'} -> {shared}" in result.stderr, result.stderr
    assert "整批未写入" in result.stderr
    assert shared.read_text() == CONFIG.format(port=port)
    assert not (home / "bin").exists()
    keys = [line for line in result.stderr.splitlines() if line.startswith(("http_headers_helper =",
                                                                            "startup_timeout_sec ="))]
    assert len(keys) == 2, result.stderr
    # The user sets the printed keys in the linked file; a rerun then has nothing to
    # write there and installs the helper.
    text = shared.read_text().replace("[mcp_servers.other]", "\n".join(keys) + "\n\n[mcp_servers.other]")
    shared.write_text(text)
    rerun = cli(tmp_path, home, "configure", home / "ai-team-os/runtime", port)
    assert rerun.returncode == 0, rerun.stderr
    assert (home / "config.toml").is_symlink() and shared.read_text() == text
    assert (home / "bin/aiteam-http-headers.py").read_bytes() == HELPER.read_bytes()
    assert json.loads(rerun.stdout)["configs"] == 0


def test_linked_helper_folder_stops_the_batch(tmp_path, port):
    home = tmp_path / ".codex"
    config = write_config(home, port)
    original = config.read_bytes()
    bins = tmp_path / "user-bin"
    bins.mkdir()
    (home / "bin").symlink_to(bins)
    result = cli(tmp_path, home, "configure", home / "ai-team-os/runtime", port)
    assert result.returncode == 1
    assert f"{home / 'bin'} -> {bins}" in result.stderr and "整批未写入" in result.stderr, result.stderr
    assert config.read_bytes() == original and list(bins.iterdir()) == []

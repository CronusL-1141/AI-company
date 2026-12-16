"""Build a hidden macOS WebKit observer in a clean, short-lived directory."""

import subprocess
from contextlib import contextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory

SOURCE = Path(__file__).resolve().parents[1] / "desktop/probes/window/task_wall.swift"


def _darwin_directory(name, env):
    directory = Path(subprocess.check_output(
        ["/usr/bin/getconf", name], env=env, text=True, timeout=10,
    ).strip())
    assert directory.is_absolute(), directory
    return directory.resolve(strict=True)


@contextmanager
def darwin_probe_directory(env):
    temp_root = _darwin_directory("DARWIN_USER_TEMP_DIR", env)
    cache_root = _darwin_directory("DARWIN_USER_CACHE_DIR", env)
    with TemporaryDirectory(prefix="desktop-webkit-", dir=temp_root) as tmp:
        directory = Path(tmp)
        # Darwin can create a cache directory with the same suffix while WebKit runs.
        cache = cache_root / directory.name
        cache.mkdir(mode=0o700)
        try:
            yield directory
        finally:
            with suppress(FileNotFoundError):
                cache.rmdir()


def sandbox_environment(directory):
    env = {"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"}
    for key in (
        "HOME", "USERPROFILE", "TMPDIR", "TMP", "TEMP", "AITEAM_DATA_DIR",
        "CLAUDE_CONFIG_DIR", "CODEX_HOME",
    ):
        value = directory / key
        value.mkdir()
        env[key] = str(value)
    env["CFFIXED_USER_HOME"] = env["HOME"]
    env["AITEAM_DB_PATH"] = str(directory / "AITEAM_DATA_DIR" / "probe.db")
    return env


def compile_probe(directory: Path) -> Path:
    cache = directory / "module-cache"
    binary = directory / "task-wall"
    subprocess.run(
        ["/usr/bin/swiftc", "-module-cache-path", str(cache), "-framework", "AppKit",
         "-framework", "WebKit", str(SOURCE), "-o", str(binary)],
        check=True,
        timeout=90,
        env=sandbox_environment(directory),
    )
    return binary

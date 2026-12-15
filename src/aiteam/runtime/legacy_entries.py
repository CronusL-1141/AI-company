"""Read the host's registrations that can still launch a local service without the lock."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import tomllib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from packaging.version import InvalidVersion, Version

from aiteam import paths
from aiteam.api_port import loopback_address
from aiteam.database_path import same_database
from aiteam.hooks.hook_core import enabled_plugin_installs
from aiteam.runtime.import_roots import import_root
from aiteam.runtime.upgrade import package_version
from aiteam.services.codex_home import resolve_installation
from aiteam.types import CodexInstallation, LegacyEntry

_MCP_NAME = "ai-team-os"
_MCP_ARGS = ["-m", "aiteam.mcp.server"]
_PYTHON = re.compile(r"python(?:3(?:\.\d+)?)?(?:\.exe)?", re.IGNORECASE)
_MAX_FILE_BYTES = 2 * 1024 * 1024
_LAST_PRELOCK_VERSION = Version("1.18.2")


def _read_text(path: Path) -> str:
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            return ""
        with path.open("rb") as stream:
            raw = stream.read(_MAX_FILE_BYTES + 1)
        return raw.decode("utf-8") if len(raw) <= _MAX_FILE_BYTES else ""
    except (OSError, UnicodeError, ValueError):
        return ""


def _json_object(path: Path) -> dict:
    try:
        value = json.loads(_read_text(path))
    except (ValueError, RecursionError):
        return {}
    return _object(value)


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def source_version(root: Path) -> str:
    """Read the matching project and runtime versions of a source checkout."""
    if not root.is_absolute():
        return ""
    try:
        project = _object(tomllib.loads(_read_text(root / "pyproject.toml")).get("project"))
    except (ValueError, RecursionError):
        return ""
    version = package_version(root / "src")
    if project.get("name") == "ai-team-os" and project.get("version") == version:
        return version.strip().removeprefix("v")
    return ""


def _absolute(value: object) -> Path | None:
    if isinstance(value, str) and "\x00" not in value:
        path = Path(value)
        if path.is_absolute():
            return path
    return None


def _python(command: object, env: dict) -> Path | None:
    if not isinstance(command, str) or not _PYTHON.fullmatch(Path(command).name):
        return None
    executable = _absolute(command)
    if executable is None and command == Path(command).name:
        executable = _absolute(shutil.which(command, path=env.get("PATH")))
    if executable is None:
        return None
    try:
        if not executable.is_file() or not os.access(executable, os.X_OK):
            return None
        # Arbitrary shell wrappers called python3 do not establish a Python import path.
        with executable.open("rb") as stream:
            magic = stream.read(4)
        if magic.startswith((b"\x7fELF", b"MZ")) or int.from_bytes(magic, "big") in {
            0xFEEDFACE, 0xFEEDFACF, 0xCEFAEDFE, 0xCFFAEDFE, 0xCAFEBABE, 0xCAFEBABF,
        }:
            return executable
    except OSError:
        pass
    return None


@dataclass(frozen=True)
class _StdioLaunch:
    location: Path
    python: Path
    code_root: Path
    env: dict
    cwd: Path | None
    config: Path | None = None
    plugin_key: str = ""


def _stdio_launch(path: Path, entry: object, *, config: Path | None = None, plugin_key: str = "",
                  project: Path | None = None) -> _StdioLaunch | None:
    entry = _object(entry)
    if entry.get("enabled") is False or entry.get("disabled") is True:
        return None
    if entry.get("type", "stdio") != "stdio" or entry.get("args") != _MCP_ARGS:
        return None
    env = entry.get("env", {})
    if not isinstance(env, dict) or any(not isinstance(value, str) or "\x00" in value for value in env.values()):
        return None
    cwd = _absolute(entry.get("cwd")) if "cwd" in entry else project
    if ("cwd" in entry and cwd is None) or (cwd is not None and not cwd.is_dir()):
        return None
    python = _python(entry.get("command"), env)
    if python is not None and (root := import_root(python, env, cwd)) is not None:
        if (root / "aiteam" / "mcp" / "server.py").is_file():
            return _StdioLaunch(path, python, root, env, cwd, config, plugin_key)
    return None


def _mcp_server(path: Path) -> object:
    return _object(_json_object(path).get("mcpServers")).get(_MCP_NAME)


def _cc_global(config: Path) -> Path:
    if config == paths.own_cc_config_dir():
        return paths.cc_global_config()
    default_global = Path(paths.CC_DEFAULT_GLOBAL_CONFIG).expanduser()
    return default_global if config == Path(paths.CC_DEFAULT_CONFIG_DIR).expanduser() else config / default_global.name


def _cc_launches(config: Path, global_file: Path) -> Iterator[_StdioLaunch]:
    if launch := _stdio_launch(global_file, _mcp_server(global_file), config=config):
        yield launch
    for key, roots in enabled_plugin_installs(config).items():
        for root in roots:
            if installed := _absolute(root):
                path = installed / ".mcp.json"
                if launch := _stdio_launch(path, _mcp_server(path), config=config, plugin_key=key):
                    yield launch


def _project_launches(project: Path) -> Iterator[_StdioLaunch]:
    if not project.is_absolute():
        return
    path = project / ".mcp.json"
    if launch := _stdio_launch(path, _mcp_server(path), project=project):
        yield launch


def cc_mcp_registrations(
    config: Path | None = None, *, db_path: Path | None = None, api_url: str | None = None,
    project: Path | None = None,
) -> tuple[tuple[Path, str], ...]:
    """Return the project registrations if requested, otherwise the profile's own registrations."""
    config = paths.cc_config_dir() if config is None else config
    launches = _project_launches(project) if project is not None else _cc_launches(config, _cc_global(config))
    confirmed = []
    for launch in launches:
        if not _selected_database(launch, db_path):
            continue
        if (db_path is not None or api_url is not None) and not _same_api(launch, api_url):
            continue
        variant = "cc_plugin" if launch.plugin_key else "unknown"
        if _source_checkout(launch.code_root) is not None:
            variant = "cc_source"
        confirmed.append((launch.code_root, variant))
    return tuple(dict.fromkeys(confirmed))


def _same_api(launch: _StdioLaunch, url: str | None) -> bool:
    configured = launch.env.get("AITEAM_API_URL")
    if not configured:
        return True
    if url is None:
        return False
    try:
        return loopback_address(configured) == loopback_address(url)
    except ValueError:
        return False


def _source_checkout(code_root: Path) -> Path | None:
    checkout = code_root.parent
    if code_root.name == "src" and (checkout / "install.py").is_file() and source_version(checkout):
        return checkout
    return None


def _prelock_version(code_root: Path) -> str:
    package = code_root / "aiteam"
    if (package / "storage" / "local_service.py").exists() or not (package / "api" / "app.py").is_file():
        return ""
    version = package_version(code_root).strip().removeprefix("v")
    try:
        return version if Version(version) <= _LAST_PRELOCK_VERSION else ""
    except InvalidVersion:
        return ""


def _command(*args: str | Path) -> str:
    argv = list(map(str, args))
    return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)


def _selected_database(launch: _StdioLaunch, db_path: Path | None) -> bool:
    if db_path is None:
        return True
    explicit = launch.env.get("AITEAM_DB_PATH")
    directory = launch.env.get(paths.DATA_DIR_ENV)
    if not (explicit or directory):
        return True
    value = explicit or str(Path(directory) / paths.DB_NAME)
    selected = _absolute(value) or (launch.cwd / value if launch.cwd is not None else None)
    return selected is not None and same_database(selected, db_path)


def _legacy_stdio(launch: _StdioLaunch, db_path: Path | None) -> LegacyEntry | None:
    if launch.env.get("AITEAM_API_URL") or not _selected_database(launch, db_path):
        return None
    version = _prelock_version(launch.code_root)
    if not version:
        return None
    if checkout := _source_checkout(launch.code_root):
        default = Path(paths.CC_DEFAULT_CONFIG_DIR).expanduser()
        args = ("--config-dir", launch.config) if launch.config is not None and launch.config != default else ()
        return LegacyEntry(launch.location, launch.code_root, "source", version,
                           _command(launch.python, checkout / "install.py", "--update", *args))
    if launch.plugin_key and launch.config is not None:
        marketplace = launch.plugin_key.partition("@")[2]
        if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", marketplace):
            steps = (
                _command("claude", "plugin", "marketplace", "update", marketplace),
                _command("claude", "plugin", "update", launch.plugin_key),
            )
            if launch.config != Path(paths.CC_DEFAULT_CONFIG_DIR).expanduser():
                if os.name == "nt":
                    steps = (f'set "CLAUDE_CONFIG_DIR={launch.config}"', *steps)
                else:
                    prefix = _command("env", f"CLAUDE_CONFIG_DIR={launch.config}")
                    steps = tuple(f"{prefix} {step}" for step in steps)
            return LegacyEntry(launch.location, launch.code_root, "plugin", version, " && ".join(steps))
    update = _command(launch.python, "-m", "pip", "install", "--upgrade",
                      "git+https://github.com/CronusL-1141/AI-company.git")
    return LegacyEntry(launch.location, launch.code_root, "package", version, update)


def _codex_server(home: Path) -> dict:
    try:
        document = tomllib.loads(_read_text(home / "config.toml"))
    except (ValueError, RecursionError):
        return {}
    return _object(_object(document.get("mcp_servers")).get(_MCP_NAME))


def _codex_command(server: dict, source: Path) -> tuple[Path, Path, Path, str, Path] | None:
    """Read the configured Python, helper, checkout, API URL and runtime directory."""
    try:
        helper_command = server.get("http_headers_helper")
        url = server.get("url")
        if server.get("enabled") is False or not isinstance(helper_command, str) or not isinstance(url, str):
            return None
        args = shlex.split(helper_command)
        if len(args) != 8 or args[2::2] != ["--api-url", "--runtime-script", "--runtime-dir"]:
            return None
        if not url.rstrip("/").endswith("/mcp") or (
            loopback_address(url.rstrip("/").removesuffix("/mcp")) != loopback_address(args[3])
        ):
            return None
    except (ValueError, RecursionError):
        return None
    python = _python(args[0], {})
    helper, runtime, directory = map(_absolute, (args[1], args[5], args[7]))
    if python is None or helper is None or runtime is None or directory is None:
        return None
    expected = source / "bin" / "aiteam-http-headers.py"
    if helper != expected:
        # An explicit home can be a symlink. Compare the home, not arbitrary aliases to a helper.
        try:
            if helper.parts[-2:] != expected.parts[-2:] or not source.samefile(helper.parents[1]):
                return None
        except (OSError, ValueError):
            return None
    if runtime.name != "codex_runtime.py" or runtime.parent.name != "scripts" or not runtime.is_file():
        return None
    return python, expected, runtime.parent.parent, args[3], directory


def codex_mcp_registration(install: CodexInstallation, receipt: dict) -> tuple[Path, Path, Path, str, Path] | None:
    """An Orca account must still select the same enabled launcher as the backing installation."""
    source = install.source
    command = _codex_command(_codex_server(install.home), source)
    if not command or not install.mirrored:
        return command
    if command != _codex_command(_codex_server(source), source):
        return None
    # A standalone v1.18.2 configure has no adapter receipt. When there is one, it must agree.
    if receipt:
        _, _, checkout, _, runtime = command
        if (_absolute(receipt.get("repo_root")) != checkout or _absolute(receipt.get("runtime_dir")) != runtime
                or _codex_command(_object(receipt.get("mcp_installed")), source) != command):
            return None
    return command


def _legacy_codex(install: CodexInstallation | None) -> LegacyEntry | None:
    # The released runtime's Unix socket handoff is not a Windows launch path.
    if os.name != "posix" or install is None:
        return None
    location = install.home / "config.toml"
    source = install.source
    receipt = _json_object(source / "hooks" / "ai-team-os-observer" / ".aiteam-codex-install.json")
    selected = codex_mcp_registration(install, receipt)
    if selected is None:
        return None
    python, helper, checkout, url, directory = selected
    code_root = checkout / "src"
    version = _prelock_version(code_root)
    if not version or source_version(checkout) != version:
        return None
    helper_source = _read_text(code_root / "aiteam" / "mcp" / "http_headers.py")
    if not helper_source or helper_source != _read_text(helper):
        return None
    if _absolute(receipt.get("repo_root")) == checkout and (checkout / "scripts" / "codex_adapter.py").is_file():
        update = _command(python, checkout / "scripts" / "codex_adapter.py", "upgrade", "--codex-home", source)
    else:
        pull = _command("git", "-C", checkout, "pull", "--ff-only")
        configure = _command(python, checkout / "scripts" / "codex_runtime.py", "configure",
                             "--api-url", url, "--runtime-dir", directory, "--codex-home", source)
        update = f"{pull} && {configure}"
    return LegacyEntry(location, code_root, "source", version, update, host="codex")


def host_legacy_entries(
    host: str, db_path: Path | None, project: Path | None = None, *, codex: CodexInstallation | None = None,
) -> tuple[LegacyEntry, ...]:
    """Read just the bound installation. A session must not report a different profile."""
    if host == "codex":
        entry = _legacy_codex(codex)
        return (entry,) if entry else ()
    config = paths.cc_config_dir()
    launches = _project_launches(project) if project is not None else _cc_launches(config, _cc_global(config))
    return tuple(entry for launch in launches if (entry := _legacy_stdio(launch, db_path)))


def find_legacy_entries(
    *,
    config_dirs: Iterable[Path] = (),
    source_roots: Iterable[Path] = (),
    db_path: Path | None = None,
) -> tuple[LegacyEntry, ...]:
    """Report pre-lock launchers from live configuration files and caller-known project roots.

    The current, bound and default Claude configurations are included. Extra configuration
    or project paths must already be known to the caller. This function reads files only.
    """
    default_config = Path(paths.CC_DEFAULT_CONFIG_DIR).expanduser()
    configs = dict.fromkeys((paths.cc_config_dir(), paths.own_cc_config_dir(), *config_dirs))
    registrations = {(config, _cc_global(config)) for config in configs if config.is_absolute()}
    registrations.add((default_config, Path(paths.CC_DEFAULT_GLOBAL_CONFIG).expanduser()))
    launches = [launch for config, global_file in sorted(registrations) for launch in _cc_launches(config, global_file)]
    for checkout in dict.fromkeys(source_roots):
        launches.extend(_project_launches(checkout))
    entries = [entry for launch in launches if (entry := _legacy_stdio(launch, db_path))]
    if entry := _legacy_codex(resolve_installation()):
        entries.append(entry)
    return tuple(dict.fromkeys(entries))

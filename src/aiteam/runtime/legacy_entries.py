"""Identify local service launchers from the hosts' active MCP registrations."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import tomllib
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from packaging.version import InvalidVersion, Version

from aiteam import paths
from aiteam.api_port import loopback_address
from aiteam.database_path import same_database
from aiteam.hooks.hook_core import enabled_plugin_installs, source_checkout
from aiteam.runtime import provider
from aiteam.runtime.import_roots import import_root
from aiteam.runtime.upgrade import package_version
from aiteam.services.codex_home import resolve_installation
from aiteam.types import CodexInstallation, LegacyEntry, RuntimeProvider

_MCP_NAME = "ai-team-os"
_MCP_ARGS = ["-m", "aiteam.mcp.server"]
_PYTHON = re.compile(r"python(?:3(?:\.\d+)?)?(?:\.exe)?", re.IGNORECASE)
_PLUGIN_REPOSITORY = "https://github.com/CronusL-1141/AI-company"
_PACKAGE_URL = f"git+{_PLUGIN_REPOSITORY}.git"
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
    python: Path | None
    # Without a resolved Python package, the plugin directory is the reported location.
    code_root: Path
    env: dict
    cwd: Path | None
    config: Path | None = None
    plugin_key: str = ""


def _stdio_options(
    entry: dict, args: list[str], project: Path | None,
) -> tuple[dict[str, str], Path | None] | None:
    if entry.get("enabled") is False or entry.get("disabled") is True:
        return None
    if entry.get("type", "stdio") != "stdio" or entry.get("args") != args:
        return None
    env = entry.get("env", {})
    if not isinstance(env, dict) or any(not isinstance(value, str) or "\x00" in value for value in env.values()):
        return None
    cwd = _absolute(entry.get("cwd")) if "cwd" in entry else project
    if ("cwd" in entry and cwd is None) or (cwd is not None and not cwd.is_dir()):
        return None
    return env, cwd


def _released_plugin(root: Path) -> bool:
    manifest = _json_object(root / ".claude-plugin" / "plugin.json")
    return (manifest.get("name") == _MCP_NAME and manifest.get("repository") == _PLUGIN_REPOSITORY
            and manifest.get("mcpServers") == "./.mcp.json")


def _stdio_launch(
    path: Path, entry: object, *, config: Path | None = None, plugin_key: str = "",
    project: Path | None = None, allow_unresolved_plugin: bool = False,
) -> _StdioLaunch | None:
    entry = _object(entry)
    options = _stdio_options(entry, _MCP_ARGS, project)
    if options is None:
        return None
    env, cwd = options
    python = _python(entry.get("command"), env)
    if python is not None and (root := import_root(python, env, cwd)) is not None:
        if (root / "aiteam" / "mcp" / "server.py").is_file():
            return _StdioLaunch(path, python, root, env, cwd, config, plugin_key)
        return None
    # The GUI may find only the system Python. The plugin identifies the launch
    # command, but its manifest version cannot identify the package it imports.
    if (allow_unresolved_plugin and plugin_key and entry.get("command") == "python3"
            and "url" not in entry and cwd is None
            and not any(env.get(name) for name in ("PATH", "PYTHONHOME", "PYTHONPATH", "PYTHONUSERBASE"))
            and _released_plugin(path.parent)):
        return _StdioLaunch(path, None, path.parent, env, cwd, config, plugin_key)
    return None


def _mcp_server(path: Path) -> object:
    return _object(_json_object(path).get("mcpServers")).get(_MCP_NAME)


def _cc_global(config: Path) -> Path:
    if config == paths.own_cc_config_dir():
        return paths.cc_global_config()
    default_global = Path(paths.CC_DEFAULT_GLOBAL_CONFIG).expanduser()
    return default_global if config == Path(paths.CC_DEFAULT_CONFIG_DIR).expanduser() else config / default_global.name


def _cc_launches(
    config: Path, global_file: Path, *, allow_unresolved_plugin: bool = False,
) -> Iterator[_StdioLaunch]:
    if launch := _stdio_launch(global_file, _mcp_server(global_file), config=config):
        yield launch
    for key, roots in enabled_plugin_installs(config).items():
        for root in roots:
            if installed := _absolute(root):
                path = installed / ".mcp.json"
                if launch := _stdio_launch(
                    path, _mcp_server(path), config=config, plugin_key=key,
                    allow_unresolved_plugin=allow_unresolved_plugin,
                ):
                    yield launch


def _project_launches(project: Path) -> Iterator[_StdioLaunch]:
    if not project.is_absolute():
        return
    path = project / ".mcp.json"
    if launch := _stdio_launch(path, _mcp_server(path), project=project):
        yield launch


def _rejects_project_mcp(path: Path) -> bool:
    # Claude Code records an explicit rejection here even while .mcp.json stays in place.
    names = _json_object(path).get("disabledMcpjsonServers")
    return isinstance(names, list) and _MCP_NAME in names


def _project_mcp_rejected(project: Path) -> bool:
    settings = project / Path(paths.CC_DEFAULT_CONFIG_DIR).name
    return any(_rejects_project_mcp(settings / name) for name in ("settings.json", "settings.local.json"))


def cc_mcp_registrations(
    config: Path | None = None, *, db_path: Path | None = None, api_url: str | None = None,
    project: Path | None = None,
) -> tuple[tuple[Path, str], ...]:
    """Return the project registrations if requested, otherwise the profile's own registrations."""
    config = paths.cc_config_dir() if config is None else config
    mcp_file = project / ".mcp.json" if project is not None else _cc_global(config)
    launches = _project_launches(project) if project is not None else _cc_launches(config, mcp_file)
    confirmed = []
    for launch in launches:
        if not _selected_database(launch.env, db_path, launch.cwd):
            continue
        if (db_path is not None or api_url is not None) and not _same_api(launch.env, api_url):
            continue
        variant = "cc_plugin" if launch.plugin_key else "unknown"
        if _source_checkout(launch.code_root) is not None:
            variant = "cc_source"
        confirmed.append((launch.code_root, variant))
    if package := _desktop_cc_registration(mcp_file, project, db_path, api_url):
        confirmed.append((package, "cc_package"))
    return tuple(dict.fromkeys(confirmed))


def _desktop_cc_registration(
    path: Path, project: Path | None, db_path: Path | None, api_url: str | None,
) -> Path | None:
    """The fixed desktop command is a client for notices and never blocks desktop setup."""
    from aiteam.desktop import install, layout

    if not path.is_absolute():
        return None
    entry = _object(_mcp_server(path))
    options = _stdio_options(entry, ["mcp"], project)
    command = _absolute(entry.get("command"))
    if options is None or command is None:
        return None
    env, cwd = options
    if (db_path is not None or api_url is not None) and not _same_api(env, api_url):
        return None
    if db_path is not None and not (env.get("AITEAM_DB_PATH") or env.get(paths.DATA_DIR_ENV)):
        try:
            root = command.parent.resolve()
            if root != layout.user_root().resolve():
                return None
            env = {**env, "AITEAM_DB_PATH": str(install.database_path(root))}
        except (OSError, RuntimeError):
            return None
    if not _selected_database(env, db_path, cwd):
        return None
    return layout.launcher_code_root(command, "aiteam")


def _same_api(env: Mapping[str, str], url: str | None) -> bool:
    configured = env.get("AITEAM_API_URL")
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


def _selected_database(env: Mapping[str, str], db_path: Path | None, cwd: Path | None = None) -> bool:
    if db_path is None:
        return True
    explicit = env.get("AITEAM_DB_PATH")
    directory = env.get(paths.DATA_DIR_ENV)
    if not (explicit or directory):
        return True
    value = explicit or str(Path(directory) / paths.DB_NAME)
    selected = _absolute(value) or (cwd / value if cwd is not None else None)
    return selected is not None and same_database(selected, db_path)


def _plugin_update(launch: _StdioLaunch) -> str:
    marketplace = launch.plugin_key.partition("@")[2]
    config = launch.config
    if config is None or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", marketplace):
        return ""
    steps = (
        _command("claude", "plugin", "marketplace", "update", marketplace),
        _command("claude", "plugin", "update", launch.plugin_key),
    )
    if config != Path(paths.CC_DEFAULT_CONFIG_DIR).expanduser():
        if os.name == "nt":
            steps = (f'set "CLAUDE_CONFIG_DIR={config}"', *steps)
        else:
            prefix = _command("env", f"CLAUDE_CONFIG_DIR={config}")
            steps = tuple(f"{prefix} {step}" for step in steps)
    return " && ".join(steps)


def _legacy_stdio(launch: _StdioLaunch, version: str) -> LegacyEntry:
    assert launch.python is not None
    if checkout := _source_checkout(launch.code_root):
        default = Path(paths.CC_DEFAULT_CONFIG_DIR).expanduser()
        args = ("--config-dir", launch.config) if launch.config is not None and launch.config != default else ()
        return LegacyEntry(launch.location, launch.code_root, "source", version,
                           _command(launch.python, checkout / "install.py", "--update", *args))
    if update := _plugin_update(launch):
        return LegacyEntry(launch.location, launch.code_root, "plugin", version, update)
    update = _command(launch.python, "-m", "pip", "install", "--upgrade", _PACKAGE_URL)
    return LegacyEntry(launch.location, launch.code_root, "package", version, update)


def _locked_version(code_root: Path, python: Path) -> str:
    package = code_root / "aiteam"
    if not all((package / file).is_file() for file in ("storage/local_service.py", "runtime/serve.py", "api/app.py")):
        return ""
    if provider.desktop_version(RuntimeProvider(kind="package", code_root=str(code_root), python=str(python))):
        return ""
    version = package_version(code_root).strip().removeprefix("v")
    try:
        Version(version)
    except InvalidVersion:
        return ""
    return version


def _stdio_entry(launch: _StdioLaunch, db_path: Path | None, *, include_locked: bool = False) -> LegacyEntry | None:
    if launch.env.get("AITEAM_API_URL") or not _selected_database(launch.env, db_path, launch.cwd):
        return None
    if launch.python is None:
        if update := _plugin_update(launch):
            return LegacyEntry(launch.location, launch.code_root, "plugin", "", update)
        return None
    if version := _prelock_version(launch.code_root):
        return _legacy_stdio(launch, version)
    if include_locked and (version := _locked_version(launch.code_root, launch.python)):
        kind = "plugin" if launch.plugin_key else "package"
        if _source_checkout(launch.code_root) is not None:
            kind = "source"
        return LegacyEntry(launch.location, launch.code_root, kind, version, "")
    return None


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


def _codex_entry(
    install: CodexInstallation | None, db_path: Path | None = None, *, include_locked: bool = False,
) -> LegacyEntry | None:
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
    prelock = _prelock_version(code_root)
    version = prelock or (_locked_version(code_root, python) if include_locked else "")
    if not version or source_version(checkout) != version:
        return None
    helper_source = _read_text(code_root / "aiteam" / "mcp" / "http_headers.py")
    if not helper_source or helper_source != _read_text(helper):
        return None
    if include_locked and not _selected_database(os.environ, db_path):
        return None
    if not prelock:
        if os.environ.get("AITEAM_API_URL", "").strip():
            return None
        return LegacyEntry(location, code_root, "source", version, "", host="codex")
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
        entry = _codex_entry(codex)
        return (entry,) if entry else ()
    config = paths.cc_config_dir()
    launches = _project_launches(project) if project is not None else _cc_launches(config, _cc_global(config))
    return tuple(entry for launch in launches if (entry := _stdio_entry(launch, db_path)))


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
    return _find_entries(config_dirs, source_roots, db_path, include_locked=False)


def find_startup_entries(
    *,
    config_dirs: Iterable[Path] = (),
    source_roots: Iterable[Path] = (),
    db_path: Path | None = None,
) -> tuple[LegacyEntry, ...]:
    """Identify enabled local startup entries for desktop setup without running them.

    An update command marks a pre-lock entry or an enabled plugin whose package version
    cannot be verified. Installations with the service lock have an empty update command.
    Desktop's bundled installation is excluded.
    """
    # Before global registration was available, the installer could write a
    # project .mcp.json instead. Receipts tell us where to look, not who may start.
    profiles, projects = set(config_dirs), set(source_roots)
    projects.add(Path.cwd())
    if checkout := source_checkout():
        projects.add(checkout)
    for record in paths.install_records():
        if record.get("host") != "cc":
            continue
        if config := _absolute(record.get("config_dir")):
            profiles.add(config)
        if baseline := _absolute(record.get("baseline")):
            projects.add(baseline)
    return _find_entries(profiles, sorted(projects), db_path, include_locked=True)


def _find_entries(
    config_dirs: Iterable[Path], source_roots: Iterable[Path], db_path: Path | None, *, include_locked: bool,
) -> tuple[LegacyEntry, ...]:
    default_config = Path(paths.CC_DEFAULT_CONFIG_DIR).expanduser()
    configs = dict.fromkeys((paths.cc_config_dir(), paths.own_cc_config_dir(), *config_dirs))
    registrations = {(config, _cc_global(config)) for config in configs if config.is_absolute()}
    registrations.add((default_config, Path(paths.CC_DEFAULT_GLOBAL_CONFIG).expanduser()))
    launches = [
        launch for config, global_file in sorted(registrations)
        for launch in _cc_launches(config, global_file, allow_unresolved_plugin=include_locked)
    ]
    projects = dict.fromkeys(source_roots)
    # One profile's user setting cannot disable project registrations for every profile.
    if not include_locked or not all(_rejects_project_mcp(config / "settings.json") for config, _ in registrations):
        for checkout in projects:
            for launch in _project_launches(checkout):
                if not include_locked or not _project_mcp_rejected(checkout):
                    launches.append(launch)
    entries = [
        entry for launch in launches if (entry := _stdio_entry(launch, db_path, include_locked=include_locked))
    ]
    if entry := _codex_entry(resolve_installation(), db_path, include_locked=include_locked):
        entries.append(entry)
    return tuple(dict.fromkeys(entries))

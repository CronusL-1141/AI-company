"""E15 compares the requesting host's installed clients with this service's interface window.

Read only the code selected by registrations and the active hook entry. The package
version, an inactive hook folder and this API's own tool code cannot prove which
contract another installation declares.
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import re
from functools import lru_cache
from pathlib import Path

from aiteam import paths
from aiteam.api import contract
from aiteam.database_path import same_database
from aiteam.desktop import install as desktop_install
from aiteam.desktop import layout
from aiteam.hooks import hook_core, hook_versions
from aiteam.runtime import legacy_entries, registry
from aiteam.runtime.import_roots import module_literals
from aiteam.services.notices import install_kind, install_scope
from aiteam.services.notices.detectors import (
    DetectContext,
    Finding,
    IncompleteEvidenceError,
    NoDataError,
    Scope,
    codex_trust,
)
from aiteam.services.notices.detectors import codex_copies as copies
from aiteam.services.notices.detectors.registration import dir_scope
from aiteam.types import CodexInstallation, ContractMismatchReason

CATALOG_ID = "host_version_mismatch"
_CC_BOOTSTRAP = "session_bootstrap.py"
_CODEX_BOOTSTRAP = "session_bootstrap_codex.py"
_CORE = "hook_core.py"
_MAX_DOCUMENT = 1024 * 1024
_PYTHON = re.compile(r"python(?:[0-9]+(?:\.[0-9]+)*)?(?:\.exe)?", re.IGNORECASE)
_HTTP_HELPER = ("src", "aiteam", "mcp", "http_headers.py")


def is_legacy_key(key: str) -> bool:
    """Recognize the retired package-version pair, including rows without a host."""
    catalog_id, _, pair = key.partition(":")
    left, sep, right = pair.partition(":")
    return bool(catalog_id == CATALOG_ID and sep
                and left.removeprefix("v")[:1].isdigit() and right.removeprefix("v")[:1].isdigit())


@lru_cache(maxsize=32)
def _literal_generation(path: Path, signature: tuple[int, ...], symbol: str, digest: str | None) -> int | None:
    """Read the installed client's top-level declaration as data, without executing it."""
    try:
        raw = copies.read_bounded(path, _MAX_DOCUMENT)
        if copies.file_signature(path) != signature or (digest and hook_versions.sha256(raw) != digest):
            return None
        tree = ast.parse(raw)
    except (NoDataError, SyntaxError, ValueError, RecursionError):
        return None
    values = module_literals(tree, symbol)
    if values is None or len(values) != 1:
        return None
    value = values[0]
    # The standalone Codex MCP header helper stores its wire number as a string.
    if symbol == "_CONTRACT" and not digest and module_literals(tree, "_CONTRACT_HEADER") != [paths.CONTRACT_HEADER]:
        return None
    if symbol == "_CONTRACT" and isinstance(value, str) and re.fullmatch(r"[0-9]{1,9}", value):
        value = int(value)
    return value if type(value) is int and 1 <= value <= 999_999_999 else None


def _generation(path: Path, symbol: str = "API_CONTRACT", *, digest: str | None = None) -> int | None:
    try:
        return _literal_generation(path, copies.file_signature(path), symbol, digest)
    except NoDataError:
        return None


def _matches(path: Path, digest: str | None) -> bool:
    try:
        return bool(digest and copies.file_signature(path)
                    and hook_versions.sha256(copies.read_bounded(path, _MAX_DOCUMENT)) == digest)
    except NoDataError:
        return False


def _document(path: Path) -> dict:
    """An absent JSON registration is empty; an unreadable one is unknown."""
    if not copies.file_signature(path, missing_ok=True):
        return {}
    try:
        value = json.loads(copies.read_bounded(path, _MAX_DOCUMENT))
    except (ValueError, UnicodeError) as exc:
        raise NoDataError from exc
    if not isinstance(value, dict):
        raise NoDataError
    return value


def _cc_bootstrap_registered(settings: dict, *paths_to_entry: str, launcher: Path | None = None) -> bool:
    hooks = settings.get("hooks", {})
    if not isinstance(hooks, dict):
        raise NoDataError
    groups = hooks.get("SessionStart", [])
    if not isinstance(groups, list):
        raise NoDataError
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            raise NoDataError
        for handler in group["hooks"]:
            if not isinstance(handler, dict):
                raise NoDataError
            command = handler.get("command")
            if handler.get("type") != "command" or not isinstance(command, str):
                continue
            try:
                args = hook_versions.command_args(command)
            except ValueError:
                continue
            if args[-1].replace("\\", "/") not in paths_to_entry:
                continue
            if launcher is not None:
                if len(args) == 4 and Path(args[0]) == launcher and args[1:3] == ["hook", "cc"]:
                    return True
            elif len(args) == 2 and _PYTHON.fullmatch(Path(args[0]).name):
                return True
    return False


def _chain_generation(home: Path, entry: Path, flat_hashes: dict | None = None) -> int | None:
    chain = entry.parent
    name, problem = hook_versions.read_current(home, chain)
    if problem is not None:
        return None
    if name is None:
        if hook_versions.stub_at(home, entry) or not copies.file_signature(entry, missing_ok=True):
            return None
        if flat_hashes is None:
            return _generation(chain / _CORE)
        core_hash = flat_hashes.get(_CORE)
        if not core_hash or not _matches(entry, flat_hashes.get(entry.name)):
            return None
        return _generation(chain / _CORE, digest=core_hash)
    if not hook_versions.stub_at(home, entry):
        return None
    generation = _manifest_generation(home, entry, name)
    return generation if hook_versions.read_current(home, chain) == (name, None) else None


def _manifest_generation(home: Path, entry: Path, release: str) -> int | None:
    chain = entry.parent
    manifest = hook_versions.read_manifest(home, chain, release)
    if manifest is None or entry.name not in manifest.entries or not (digest := manifest.files.get(_CORE)):
        return None
    version = chain / hook_versions.VERSIONS / release
    if not _matches(version / entry.name, manifest.files[entry.name]):
        return None
    return _generation(version / _CORE, digest=digest)


def _desktop_hook_generation(program: Path, host: str, home: Path, entry: Path) -> int | None:
    """The fixed desktop launcher selects its build's release before entering the hook."""
    launcher = layout.executable(program, "aiteam-host")
    try:
        build = layout.launcher_version(launcher, "aiteam-host")
        if not build:
            return None
        releases = _document(build / "build.json").get("hook_releases")
        release = releases.get(host) if isinstance(releases, dict) else None
        if not isinstance(release, str) or not hook_versions.valid_name(release):
            return None
        if not hook_versions.stub_at(home, entry):
            return None
        generation = _manifest_generation(home, entry, release)
        return generation if layout.launcher_version(launcher, "aiteam-host") == build else None
    except (NoDataError, layout.PackageError):
        return None


def _cc_hook_clients(config: Path, settings: dict) -> list[tuple[int | None, str]]:
    if settings.get("disableAllHooks") is True:
        return []
    installed = hook_core.enabled_plugin_installs(config)
    entry = paths.cc_main_chain_dir() / _CC_BOOTSTRAP
    entry_spellings = (entry.as_posix(), f"{hook_core.cc_main_chain_command_dir()}/{entry.name}")
    owner = paths.main_chain_owner().get("installed_by")
    if owner == "package":
        kind = install_kind.detect_sync("cc")
        if kind.kind == "cc-package":
            program = Path(kind.baseline)
            launcher = layout.executable(program, "aiteam-host")
            if _cc_bootstrap_registered(settings, *entry_spellings, launcher=launcher):
                return [(_desktop_hook_generation(program, "cc", config, entry), kind.variant)]
    if _cc_bootstrap_registered(settings, *entry_spellings):
        if owner == "plugin" and not any(installed.values()):
            return []
        if owner in ("source", "plugin"):
            return [(_chain_generation(config, entry), f"cc_{owner}")]
        return [(None, "unknown")]
    clients = []
    for install in (path for roots in installed.values() for path in roots):
        root = Path(install)
        hooks = root / "hooks"
        if (root.is_absolute() and _cc_bootstrap_registered(
                _document(hooks / "hooks.json"), f"${{CLAUDE_PLUGIN_ROOT}}/hooks/{_CC_BOOTSTRAP}",
        ) and copies.file_signature(hooks / _CC_BOOTSTRAP, missing_ok=True)):
            clients.append((_generation(hooks / _CORE), "cc_plugin"))
    return clients


def _service_target(db_url: str) -> tuple[Path | None, str | None]:
    path = install_scope.database_path(db_url)
    if path is None:
        return None, None
    try:
        running = registry.load(path)
    except registry.RuntimeConflict:
        return path, None
    return path, running.url if running is not None and running.pid == os.getpid() else None


def _cc_clients(db_url: str, project: str) -> tuple[list[tuple[int | None, str]], list[tuple[int | None, str]]]:
    config = paths.cc_config_dir()
    try:
        clients = _cc_hook_clients(config, _document(config / "settings.json"))
    except NoDataError:
        clients = [(None, "unknown")]
    database, url = _service_target(db_url)
    if database is None:
        return clients, []

    def stdio(directory: Path | None) -> list[tuple[int | None, str]]:
        return [(_generation(root / "aiteam" / "hooks" / _CORE), variant)
                for root, variant in legacy_entries.cc_mcp_registrations(
                    config, db_path=database, api_url=url, project=directory,
                )]

    return [*clients, *stdio(None)], stdio(Path(project)) if project else []


def _http_helper(server: dict) -> tuple[list[str], str] | None:
    command, url = server.get("http_headers_helper"), server.get("url")
    if not isinstance(command, str) or not isinstance(url, str) or not url.rstrip("/").endswith("/mcp"):
        return None
    try:
        argv = hook_versions.command_args(command)
        endpoint = url.rstrip("/").removesuffix("/mcp")
        if (len(argv) != 4 or argv[2] != "--api-url"
                or registry.local_address(endpoint) != registry.local_address(argv[3])):
            return None
    except (ValueError, registry.RuntimeConflict):
        return None
    return argv, endpoint


def _manual_http_helper(server: dict) -> tuple[Path, str] | None:
    """Recognize the documented direct, read-only source helper and its endpoint."""
    if (selected := _http_helper(server)) is None:
        return None
    argv, endpoint = selected
    python, helper = map(Path, argv[:2])
    if (not _PYTHON.fullmatch(python.name) or (not python.is_absolute() and argv[0] != python.name)
            or not helper.is_absolute() or helper.parts[-4:] != _HTTP_HELPER):
        return None
    if not legacy_entries.source_version(helper.parents[3]):
        return None
    return helper, endpoint


def _desktop_http_helper(server: dict, receipt: dict) -> tuple[Path, str] | None:
    """The package's receipt must still match the configured fixed command and address."""
    if (receipt.get("provider") != "package" or server.get("enabled") is False
            or "http_headers_helper_env_vars" in server):
        return None
    recorded = receipt.get("mcp_installed", {})
    if any(server.get(key) != recorded.get(key) for key in ("url", "http_headers_helper")):
        return None
    if (selected := _http_helper(server)) is None:
        return None
    argv, endpoint = selected
    launcher = layout.executable(Path(receipt["program_root"]), "aiteam-host")
    return (launcher, endpoint) if Path(argv[0]) == launcher and argv[1] == "http-headers" else None


def _codex_mcp_server(config: dict) -> dict:
    servers = config.get("mcp_servers", {})
    server = servers.get("ai-team-os", {}) if isinstance(servers, dict) else {}
    return server if isinstance(server, dict) else {}


def _desktop_mcp_clients(selected: tuple[Path, str], install: CodexInstallation, db_url: str,
                         receipt: dict) -> list[tuple[int | None, str]]:
    variant = "codex_package"
    if install.mirrored:
        try:
            source = _codex_mcp_server(codex_trust.read_config(install.source))
            if _desktop_http_helper(source, receipt) != selected:
                return [(None, variant)]
        except NoDataError:
            return [(None, variant)]
    launcher, endpoint = selected
    database, listening = _service_target(db_url)
    if database is None or listening is None:
        return [(None, variant)]
    if registry.local_address(listening) != registry.local_address(endpoint):
        return []
    try:
        if not same_database(database, desktop_install.database_path(launcher.parent)):
            return []
    except layout.PackageError:
        return [(None, variant)]
    code = layout.launcher_code_root(launcher, "aiteam-host")
    generation = _generation(code / "aiteam" / "hooks" / _CORE) if code is not None else None
    return [(generation, variant)]


def _codex_mcp_clients(install: CodexInstallation, db_url: str, receipt: dict,
                       config: dict) -> list[tuple[int | None, str]]:
    server = _codex_mcp_server(config)
    if not server or server.get("enabled") is False:
        return []
    contract_headers = {paths.CONTRACT_HEADER.lower(), paths.CONTRACT_NEEDS_HEADER.lower()}
    for field in ("http_headers", "env_http_headers"):
        headers = server.get(field, {})
        if not isinstance(headers, dict) or any(name.lower() in contract_headers for name in headers):
            return [(None, "codex")]
    if desktop := _desktop_http_helper(server, receipt):
        return _desktop_mcp_clients(desktop, install, db_url, receipt)
    registration = legacy_entries.codex_mcp_registration(install, receipt)
    if registration is None:
        if install.mirrored:
            return [(None, "codex")]
        manual = _manual_http_helper(server)
        if manual is None:
            return []
        helper, url = manual
        checkout = None
    else:
        _, helper, checkout, url, _ = registration
    _, listening = _service_target(db_url)
    if listening is None:
        return [(None, "codex")]
    if registry.local_address(listening) != registry.local_address(url):
        return []
    if checkout is None:
        return [(_generation(helper, "_CONTRACT"), "codex_manual")]
    helper_hash = receipt.get("helper_sha256")
    if not helper_hash:
        return [(None, "codex")]
    return [(_generation(helper, "_CONTRACT", digest=helper_hash), "codex"),
            (_generation(checkout / "src" / "aiteam" / "hooks" / _CORE), "codex")]


def _codex_hook_clients(install: CodexInstallation, receipt: dict, config: dict) -> list[tuple[int | None, str]]:
    """Trust belongs to the requesting account, the active version to the proven observer."""
    try:
        trusted = codex_trust.trusted_adapter_hooks(install.home, config)
    except NoDataError:
        return [(None, "codex")] if receipt else []
    observer = install.source / "hooks" / copies.OBSERVER_DIRNAME
    clients = []
    package = receipt.get("provider") == "package"
    variant = "codex_package" if package else "codex"
    for hook in sorted(trusted, key=lambda hook: hook.path):
        entry, program = hook
        if entry.name != _CODEX_BOOTSTRAP:
            continue
        generation = None
        try:
            if entry.name in receipt.get("files", ()) and entry.parent.samefile(observer):
                selected = observer / entry.name
                if program is not None and package and program == Path(receipt["program_root"]):
                    generation = _desktop_hook_generation(program, "codex", install.source, selected)
                elif not package and program is None:
                    generation = _chain_generation(install.source, selected, receipt["sha256"])
        except OSError:
            pass  # A missing registration cannot prove that a previous mismatch was repaired.
        clients.append((generation, variant))
    return clients


def _codex_clients(db_url: str, install: CodexInstallation) -> list[tuple[int | None, str]]:
    config = codex_trust.read_config(install.home)
    try:
        receipt = copies.read_receipt(install.source)
    except NoDataError:
        receipt = {}
    clients = _codex_hook_clients(install, receipt, config)
    clients.extend(_codex_mcp_clients(install, db_url, receipt, config))
    if install.mirrored:
        return [(generation, "codex_package_mirror" if variant == "codex_package" else "codex_mirror")
                for generation, variant in clients]
    return clients


class HostVersionsDetector:
    """When an installed client would be refused, tell only its host and configuration."""

    name = "host_versions"
    catalog_ids = (CATALOG_ID,)
    timing = frozenset({"session_start"})
    hosts = frozenset({"cc", "codex"})
    timeout_s = 0.3

    def applies(self, ctx: DetectContext) -> bool:
        return True

    def scope(self, ctx: DetectContext) -> Scope:
        prefix = install_scope.key_prefix(CATALOG_ID, ctx.host, ctx.codex)
        project = install_scope.project_prefix(CATALOG_ID, ctx.host, install_scope.project_directory(ctx))
        return Scope(prefixes=tuple(value for value in (prefix, project) if value))

    async def detect(self, ctx: DetectContext) -> list[Finding]:
        prefix = install_scope.key_prefix(CATALOG_ID, ctx.host, ctx.codex)
        if prefix is None:
            raise NoDataError
        directory = install_scope.project_directory(ctx)
        if ctx.host == "cc":
            clients, project_clients = await asyncio.to_thread(_cc_clients, ctx.repo.db_url, directory)
        else:
            if ctx.codex is None:
                raise NoDataError
            clients = await asyncio.to_thread(_codex_clients, ctx.repo.db_url, ctx.codex)
            project_clients = []
        if not clients and not project_clients:
            raise NoDataError
        findings = self._findings(clients, prefix, ctx.host)
        if project_prefix := install_scope.project_prefix(CATALOG_ID, ctx.host, directory):
            findings.extend(self._findings(project_clients, project_prefix, ctx.host, dir_scope(directory)))
        if any(generation is None for generation, _ in (*clients, *project_clients)):
            raise IncompleteEvidenceError(findings)
        return findings

    @staticmethod
    def _findings(clients: list[tuple[int | None, str]], prefix: str, host: str, project: str = "") -> list[Finding]:
        window = contract.CONTRACT_WINDOW
        findings = {}
        for generation, install_variant in clients:
            if generation is None:
                continue
            mismatch = contract.refusal(str(generation), None, window)
            if mismatch is None:
                continue
            if mismatch.reason == ContractMismatchReason.CLIENT_TOO_OLD:
                variant = f"client_{install_variant}"
                other = window.oldest_client
            else:
                variant = "service"
                other = window.current
            key = f"{prefix}{variant}:{generation}:{other}"
            findings[key] = Finding(CATALOG_ID, key, {"mine": str(generation), "other": str(other)},
                                    variant=variant, host=host, project_id=project)
        return list(findings.values())

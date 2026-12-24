"""Explicit Codex desktop integration for one physical configuration root."""

from __future__ import annotations

import hashlib
import logging
import os
import runpy
import stat
import tomllib
from pathlib import Path

from aiteam.desktop import codex_registration, codex_transaction, install, layout
from aiteam.desktop.adapter_state import read_state, write_state
from aiteam.desktop.layout import PackageError
from aiteam.hooks import hook_versions
from aiteam.services import codex_receipt, managed_paths
from aiteam.types import AdapterAction, AdapterPhase, AdapterResult, AdapterTarget

logger = logging.getLogger(__name__)

OBSERVER = Path("hooks") / "ai-team-os-observer"
RECEIPT = OBSERVER / ".aiteam-codex-install.json"
HELPER = Path("bin/aiteam-http-headers.py")
MANIFEST = Path("hooks.json")
CONFIG = Path("config.toml")
_MCP_METADATA = ("mcp_before", "mcp_installed", "helper_sha256", "runtime_dir")


def _read(root: Path, path: Path, *, follow: bool = False) -> bytes | None:
    seen = managed_paths.inspect(root, root / path, follow=follow)
    if seen.kind == "absent" or (follow and seen.kind == "linked" and not seen.present):
        return None
    if seen.kind != "file" and not (follow and seen.kind == "linked"):
        raise PackageError("codex_path_conflict", f"Codex {path} 不是可安全修改的普通文件。")
    return seen.data


def _configuration(root: Path, *, follow: bool = False) -> tuple[str, dict]:
    raw = _read(root, CONFIG, follow=follow)
    try:
        text = raw.decode("utf-8") if raw is not None else ""
        servers = tomllib.loads(text).get("mcp_servers", {})
        server = servers.get("ai-team-os", {}) if isinstance(servers, dict) else None
    except (UnicodeError, ValueError) as exc:
        raise PackageError("codex_mcp_invalid", "Codex config.toml 无法解析，原配置已保留。") from exc
    if not isinstance(server, dict):
        raise PackageError("codex_mcp_invalid", "Codex 的 AI Team OS MCP 表结构无效。")
    return text, server


def _receipt(root: Path, *, follow: bool = False) -> dict:
    raw = _read(root, RECEIPT, follow=follow)
    if raw is None:
        return {}
    receipt, problem = codex_receipt.parse(raw)
    if problem:
        raise PackageError("codex_receipt_invalid", f"Codex 安装回执无效（{problem}）。请先核对原安装。")
    return receipt


def _recorded_receipt(raw: bytes | None) -> dict:
    """The receipt as the recovery record has it; empty when there was none then."""
    receipt, problem = codex_receipt.parse(raw) if raw is not None else ({}, "")
    if problem:
        raise PackageError("codex_state_invalid", "本机恢复记录中的 Codex 安装回执无效。")
    return receipt


def _from_source(receipt: dict) -> dict:
    if receipt and receipt.get("provider", "source") == "source":
        return {"root": receipt.get("repo_root"), "python": receipt.get("python"),
                "helper_sha256": receipt.get("helper_sha256")}
    return {}


def _source_paths(source: dict) -> tuple[Path, Path]:
    source_root, source_python = source.get("root"), source.get("python")
    if not all(isinstance(value, str) and value and "\0" not in value for value in (source_root, source_python)):
        raise PackageError("codex_prior_source_unverified", "原 Codex 源码目录或 Python 没有可验证的安装记录。")
    root, python = Path(source_root), Path(source_python)
    if not root.is_absolute() or not python.is_absolute():
        raise PackageError("codex_prior_source_unverified",
                           f"原 Codex 源码或 Python 路径不是绝对路径：{root}，{python}。")
    _source_file(root / "plugin/harness/codex/surface.py")
    _source_file(python)
    if not os.access(python, os.X_OK):
        raise PackageError("codex_prior_source_unverified", f"原 Codex Python 无法执行：{python}。")
    return root, python


def _source_file(path: Path) -> None:
    try:
        mode = path.stat().st_mode
    except FileNotFoundError as exc:
        raise PackageError("codex_prior_source_missing", f"原 Codex 源码或 Python 文件不存在：{path}。") from exc
    if not stat.S_ISREG(mode):
        raise PackageError("codex_prior_source_unverified", f"原 Codex 源码或 Python 位置不是文件：{path}。")


def _policy(target: AdapterTarget) -> dict:
    # Load the desktop build's standard-library installer rules, including when
    # selecting a source checkout whose original script predates desktop setup.
    script = target.version_dir / "materials/scripts/codex_adapter.py"
    if not script.is_file() or not script.resolve().is_relative_to(target.version_dir.resolve()):
        raise PackageError("missing_materials", "桌面构建缺少 Codex 接入规则，请修复安装。")
    return runpy.run_path(str(script), run_name="_aiteam_desktop_codex_policy")


def _transport(server: dict) -> str:
    if set(server) & {"command", "args"}:
        return "stdio"
    if "url" in server:
        return "http"
    return "unknown" if server else "none"


def _status(target: AdapterTarget, state: dict) -> AdapterResult:
    receipt = _receipt(target.root, follow=True)
    manifest = _read(target.root, MANIFEST, follow=True)
    _, server = _configuration(target.root, follow=True)
    release = hook_versions.current(target.root, target.root / OBSERVER, known=receipt.get("files", []))
    provider = receipt.get("provider", "source") if receipt else "none"
    if state.get("operation"):
        return _result(target, ok=False, reason="codex_operation_pending",
                       message="此 Codex 配置根有未完成的接入，请继续操作或撤回。",
                       provider=provider, transport=_transport(server), hook_version=release.name or "")
    if provider == "package" and not state.get("active"):
        raise PackageError("codex_desktop_receipt_missing", "此 Codex 根缺少可验证的桌面接入前值，请先恢复接入记录。")
    if state.get("active"):
        # Compare recorded fields to what is on disk. This also distinguishes
        # changing a command from merely keeping an install receipt around.
        codex_transaction.check_active(target.root, manifest, server, state["active"])
    elif not receipt and any(codex_transaction.manifest_document(manifest).get("hooks", {}).values()):
        provider = "other"
    if receipt and (release.layout not in {"flat", "versioned"}
                    or (release.layout == "versioned" and not release.whole)):
        raise PackageError("codex_hook_drift", "Codex 入口桩或版本目录不完整，请修复接入。")
    message = "已登记。配置改动需要重新载入 Codex。" if receipt else "此处没有登记 AI Team OS 的 Codex 接入。"
    return _result(target, provider=provider, transport=_transport(server), hook_version=release.name or "",
                   message=message)


def _old_manifest(policy: dict, target: AdapterTarget, receipt: dict) -> dict:
    if not receipt:
        return {}
    if receipt.get("provider") == "package":
        if Path(receipt["program_root"]) != target.program_root:
            raise PackageError("codex_foreign_program", "此 Codex 配置根已由另一桌面程序登记。")
        return policy["installed_manifest"](
            target.version_dir / "materials", target.root, layout.executable(target.program_root, "aiteam-host"),
            package=True,
        )
    _, python = _source_paths(_from_source(receipt))
    return policy["installed_manifest"](target.version_dir / "materials", target.root, python)


def _mcp_plan(policy: dict, target: AdapterTarget, receipt: dict, server: dict, executable: Path) -> tuple:
    kept = []
    transport = _transport(server)
    metadata = {key: receipt[key] for key in _MCP_METADATA if key in receipt}
    source_hooks_only = receipt and receipt.get("hooks_only", not receipt.get("mcp_installed"))
    if target.hooks_only or transport == "stdio" or source_hooks_only or "startup_timeout_ms" in server:
        if transport == "stdio":
            kept.append("MCP 保持原 stdio 配置，仍由原启动命令处理。")
        elif transport == "http":
            kept.append("MCP 保持原 HTTP 配置，未更换原启动命令。")
        else:
            kept.append("仅登记 Hook，保留当前 MCP 配置。")
        return {}, {}, metadata, transport, kept
    if os.name == "nt" or "http_headers_helper_env_vars" in server:
        raise PackageError("codex_http_helper_unverified",
                           "本机 Codex 的 HTTP helper 如何接收参数尚未验证，原配置已保留。")
    url = policy["normalize_api_url"](target.root, target.api_url)
    old = receipt.get("mcp_installed", {})
    if server:
        if (not {"url", "http_headers_helper"} <= old.keys()
                or any(server.get(key) != old[key] for key in ("url", "http_headers_helper"))):
            raise PackageError("codex_mcp_conflict", "现有 Codex MCP 连接地址或 helper 无法归属，原配置已保留。")
        if policy["normalize_api_url"](target.root, server["url"]) != url:
            raise PackageError("codex_mcp_address_conflict", "Codex 的 MCP 地址与此操作使用的地址不同，原配置已保留。")
        if receipt.get("provider") != "package":
            helper = _read(target.root, HELPER)
            if helper is None or hook_versions.sha256(helper) != receipt.get("helper_sha256"):
                raise PackageError("codex_mcp_conflict", "现有 Codex MCP helper 缺失或已改动，原配置已保留。")
    elif old:
        raise PackageError("codex_mcp_conflict", "原有 Codex MCP 配置已移走，请先核对本机配置。")
    if target.provider == "source":
        files, metadata = policy["desktop_source_mcp"](target.materials, target.root, executable, url, receipt)
        fields = metadata["mcp_installed"]
    else:
        files = {}
        fields = {"url": url + "/mcp/", "http_headers_helper": hook_versions.command_line(
            [str(executable), "http-headers", "--api-url", url],
        )}
        if "startup_timeout_sec" not in server:
            fields["startup_timeout_sec"] = 45
        before = dict(receipt.get("mcp_before", {}))
        for key in fields:
            before.setdefault(key, {"present": key in server, "value": server.get(key)})
        # Retain a source helper's file proof for an explicit switch back.
        metadata.update(mcp_before=before, mcp_installed=fields)
    changes = {key: {"before": server.get(key), "after": value} for key, value in fields.items()
               if server.get(key) != value and (key != "startup_timeout_sec" or key not in server)}
    return changes, files, metadata, "http", kept


def _replacing_service(target: AdapterTarget) -> bool:
    """Whether the running service gives way to the one of this target: a program change is under way, or previewed."""
    from aiteam.desktop import handoff, program_state

    change = program_state.pending(target.program_root)
    if change is not None:
        return handoff.changes_source(change)
    return target.version_dir != layout.selected_version(target.program_root)


def _answers_calls(policy: dict, target: AdapterTarget) -> bool:
    """Whether this target's service answers Codex's own calls. The rules of an earlier release know no calls."""
    return "service_calls" in policy and policy["service_calls"](target.materials) is not None


def _executable(target: AdapterTarget) -> Path:
    return target.source_python or layout.executable(target.program_root, "aiteam-host")


def _usable_executable(target: AdapterTarget) -> Path:
    executable = _executable(target)
    if target.source_root:
        _source_paths({"root": str(target.source_root), "python": str(executable)})
    elif not executable.is_file() or executable.resolve() != executable or not os.access(executable, os.X_OK):
        raise PackageError("missing_launcher", "找不到可用的桌面固定入口 aiteam-host。")
    return executable


def _connection_kept(target: AdapterTarget, server: dict, receipt: dict) -> bool:
    """Whether the MCP entry is not of this target's installation, which then does not know the service behind it."""
    helper = server.get("http_headers_helper")
    if not helper or helper != receipt.get("mcp_installed", {}).get("http_headers_helper"):
        return True
    host = hook_versions.command_line([str(layout.executable(target.program_root, "aiteam-host")), "http-headers"])
    return helper.startswith(host) != (target.provider == "package")


def _calling(policy: dict, target: AdapterTarget, document: dict, server: dict, receipt: dict) -> tuple[dict, str]:
    """(the registration with Codex calling the service where it can, why it cannot here)."""
    package = target.provider == "package"
    document, why = policy["plan_registration"](
        target.materials, target.root, _executable(target), document, server, package=package,
        connection_kept=_connection_kept(target, server, receipt), replacing_service=_replacing_service(target),
        database=install.database_path(target.program_root) if package else None)
    return document, why[0] if why else ""


def unswitched(target: AdapterTarget) -> str:
    """Why the hooks of this root still start a process each, for the user; "" when they do not have to.

    Asked once an operation is over, so what cannot be read any more must not turn it into a failure.
    """
    try:
        policy = _policy(target)
        if not _answers_calls(policy, target):
            return ""
        document = codex_transaction.manifest_document(_read(target.root, MANIFEST, follow=True))
        return _calling(policy, target, document, _configuration(target.root, follow=True)[1],
                        _receipt(target.root, follow=True))[1]
    except (OSError, RuntimeError, ValueError) as exc:
        logger.warning("Why Codex's hooks of %s still start processes could not be told: %s", target.root, exc)
        return ""


def _registration(policy: dict, target: AdapterTarget, manifest: bytes | None, server: dict, receipt: dict,
                  prior: dict) -> tuple[bytes | None, set[str], str]:
    """(the registration file for this target, the OS scripts it ran so far, why it stays with commands).

    ``manifest``: the file to start from. ``server``, ``receipt``: the MCP entry and the record of it, as the
    operation leaves them.
    """
    document = codex_transaction.manifest_document(manifest)
    desired = policy["installed_manifest"](target.materials, target.root, _executable(target),
                                           package=target.provider == "package")
    answers = _answers_calls(policy, target)
    changes, registered = codex_registration.plan(document, desired, prior, target.root / OBSERVER, append=not answers)
    document, why = codex_registration.apply(document, changes, forward=True), ""
    if answers:
        document, why = _calling(policy, target, document, server, receipt)
    return codex_transaction.manifest_bytes(manifest, document), registered, why


def _connect(target: AdapterTarget, state: dict, policy: dict, *,
             repairing: bool = False) -> tuple[dict, dict[Path, bytes]]:
    """(the plan of this connection, the version files to put in place first).

    A release whose service does not answer Codex's calls gets the commands back: the
    registration is first taken to what it was before the calls. The program of that
    release cannot read their record either, so the plan has the ``active`` to leave it.
    """
    root = target.root
    manifest, (text, server), receipt = _read(root, MANIFEST), _configuration(root, follow=True), _receipt(root)
    active = state.get("active", [])
    if repairing and not receipt:
        receipt = _recorded_receipt(codex_transaction.recorded_file(active, RECEIPT))
    if receipt.get("provider") == "package" and not active:
        raise PackageError("codex_desktop_receipt_missing", "此 Codex 根缺少可验证的桌面接入前值，请先恢复接入记录。")
    codex_transaction.check_active(root, manifest, server, active, repairing=repairing)
    executable = _usable_executable(target)
    base, earlier, later = ((manifest, active, []) if _answers_calls(policy, target)
                            else codex_transaction.before_calls(manifest, active))
    # What is taken back to an earlier step runs the commands of that step's receipt.
    then = _recorded_receipt(codex_transaction.restored_file(root, later, RECEIPT)) if later else receipt
    prior = _old_manifest(policy, target, then)
    mcp, helper, metadata, transport, kept = _mcp_plan(policy, target, receipt, server, executable)
    if mcp:
        _read(root, CONFIG, follow=False)
        policy["edit_mcp_config"](text, {key: edit["after"] for key, edit in mcp.items()}, set())
    registration, registered, why = _registration(
        policy, target, base, {**server, **{key: edit["after"] for key, edit in mcp.items()}}, metadata, prior)
    if not _answers_calls(policy, target) and codex_registration.has_calls(
            codex_transaction.manifest_document(registration)):
        kept.append("hooks.json 里还有由 Codex 直接调用服务的注册，这个版本的服务答不了，每次工具调用会多出两段红字。"
                    "请在 hooks.json 里删掉类型是 mcp_tool、服务器是 ai-team-os 的条目。")
    hooks_only = not metadata.get("mcp_installed")
    files, release, warnings = policy["desktop_hook_plan"](
        target.materials, root, executable, receipt, registered,
        program_root=target.program_root if target.provider == "package" else None,
        hooks_only=hooks_only, mcp_metadata=metadata,
    )
    if target.provider == "package":
        build = layout.read_object(target.version_dir / "build.json")
        releases = build.get("hook_releases")
        if not isinstance(releases, dict) or releases.get("codex") != release:
            raise PackageError("codex_build_hook_missing",
                               "此构建的 Codex Hook 版本与接入文件不一致，请更新或修复桌面程序。")
    staged = {path: content for path, content in files.items()
              if hook_versions.VERSIONS in path.relative_to(root).parts}
    files = codex_transaction.file_changes(root, (files | helper).items(), exclude=staged)
    edit = {**codex_transaction.registration_edit(manifest, registration), "mcp": mcp, "files": files,
            "source": _from_source(receipt),
            "mcp_table_present": "ai-team-os" in tomllib.loads(text).get("mcp_servers", {})}
    plan = {"edits": [edit], "forward": True, "release": release, "provider": target.provider,
            "transport": transport, "kept": kept + warnings, "unswitched": why}
    if later:
        net = codex_transaction.registration_edit(base, registration)
        plan["active"] = [*earlier, codex_transaction.combined([*later, edit], net)]
    return plan, staged


def _selection(target: AdapterTarget) -> str:
    return hashlib.sha256(target.model_dump_json(exclude={"root_id"}).encode()).hexdigest()


def _plan(target: AdapterTarget, action: AdapterAction, state: dict, policy: dict) -> tuple[dict, dict[Path, bytes]]:
    if action not in {"disconnect", "detach"}:
        return _connect(target, state, policy, repairing=action == "repair")
    return _disconnect(target, state, discard_source=action == "detach"), {}


def _disconnect(target: AdapterTarget, state: dict, *, discard_source: bool) -> dict:
    active = state.get("active", [])
    receipt = _receipt(target.root, follow=True)
    if receipt.get("provider") == "package" and not active:
        raise PackageError("codex_desktop_receipt_missing", "此 Codex 根缺少可验证的桌面接入前值，请先恢复接入记录。")
    source = active[0]["source"] if active else _from_source(receipt)
    _, server = _configuration(target.root, follow=True)
    kept = ["已备齐的 Hook 版本保留，供仍在运行的宿主使用。"] if active else []
    removing_source = discard_source and bool(active and source)
    edits = active
    if removing_source:
        prior = _restored_source_receipt(target.root, active)
        edits = codex_transaction.detach_edits(_read(target.root, MANIFEST), server, active, prior, OBSERVER)
        kept.append("已选择断开且不恢复原 Codex 源码注册。")
    for edit in reversed(edits):
        for key, values in edit["mcp"].items():
            if values["before"] is None:
                server.pop(key, None)
            else:
                server[key] = values["before"]
    provider = "source" if source and not removing_source else "none"
    plan = {"edits": edits, "forward": False, "release": "", "provider": provider,
            "transport": _transport(server), "kept": kept}
    if removing_source:
        plan["discard_source"] = True
    return plan


def _restored_source_receipt(root: Path, active: list[dict]) -> dict:
    raw = codex_transaction.restored_file(root, active, RECEIPT)
    receipt, problem = codex_receipt.parse(raw) if raw is not None else ({}, "缺少记录")
    if problem or receipt.get("provider", "source") != "source":
        raise PackageError("codex_state_invalid", "无法核实迁移前的 Codex 源码接入回执。")
    return receipt


def _check_restore_source(target: AdapterTarget, active: list[dict], server: dict) -> None:
    source = active[0]["source"]
    if not source:
        return
    helper_edit = next((edit["mcp"]["http_headers_helper"] for edit in active
                        if "http_headers_helper" in edit["mcp"]), {})
    restoring_http = bool(helper_edit.get("before"))
    if restoring_http:
        helper = codex_transaction.restored_file(target.root, active, HELPER)
        if helper is None or hook_versions.sha256(helper) != source["helper_sha256"]:
            raise PackageError("codex_recovery_conflict", f"原 Codex HTTP helper 无法核实：{target.root / HELPER}。")
        prior = _restored_source_receipt(target.root, active)
        if server.get("url") != prior.get("mcp_installed", {}).get("url"):
            raise PackageError("codex_recovery_conflict", f"Codex MCP 地址已改动：{target.root / CONFIG}。")
    root, _ = _source_paths(source)
    if restoring_http:
        _source_file(root / "scripts/codex_runtime.py")


def _has_package_mcp(program: Path, server: dict) -> bool:
    for key in ("command", "http_headers_helper"):
        value = server.get(key)
        if not isinstance(value, str):
            continue
        try:
            direct = key == "command" or "http_headers_helper_env_vars" in server
            executable = Path(value) if direct else Path(hook_versions.command_args(value)[0])
        except ValueError:
            if str(program) in value:
                return True
            continue
        if executable.is_absolute() and executable.parent.resolve() == program.resolve():
            return True
    return False


def _pending(target: AdapterTarget, plan: dict, policy: dict, *, reverse: bool = False,
             verify_restore: bool = False) -> tuple:
    """(files to write, whether the registration changes, the MCP configuration to write), each empty when done."""
    root = target.root
    edits, forward = plan["edits"], plan["forward"] != reverse
    disconnect = not plan["forward"] and not reverse
    writes = codex_transaction.file_writes(root, edits, forward, policy, retain_stubs=disconnect)
    manifest = _read(root, MANIFEST)
    hooks = codex_transaction.rendered_registration(manifest, edits, forward)
    text, server = _configuration(root, follow=True)
    mcp = codex_transaction.render_mcp(policy, text, server, edits, forward)
    projected_server = server
    if mcp is not None:
        _read(root, CONFIG)
        projected_server = tomllib.loads(mcp.decode()).get("mcp_servers", {}).get("ai-team-os", {})
    if disconnect:
        projected_hooks = codex_transaction.manifest_document(hooks)
        launcher = layout.executable(target.program_root, "aiteam-host")
        if codex_registration.references_launcher(projected_hooks, launcher) or _has_package_mcp(
            target.program_root, projected_server,
        ):
            raise PackageError("codex_program_referenced", "保留的 Codex 注册仍引用桌面程序，请先在 Codex 中核对。")
    restoring_disconnect = disconnect and not plan.get("discard_source")
    pending = writes, hooks != manifest, mcp
    undoing_connect = reverse and plan["forward"] and any(pending)
    if verify_restore and edits and (restoring_disconnect or undoing_connect):
        _check_restore_source(target, edits, projected_server)
    return pending


def _publish(target: AdapterTarget, plan: dict, policy: dict, *, reverse: bool = False) -> None:
    root = target.root
    writes, _, _ = _pending(target, plan, policy, reverse=reverse, verify_restore=True)
    if plan["forward"] != reverse:
        if plan["release"]:
            codex_transaction.check_stage(root, OBSERVER, plan["release"])
        for entry in writes:
            codex_transaction.write_file(root, *entry)
    # Re-read use-facing files after touching the Hook files; the user can edit
    # them between individual atomic replaces.
    edits, forward = plan["edits"], plan["forward"] != reverse
    manifest = _read(root, MANIFEST)
    hooks = codex_transaction.rendered_registration(manifest, edits, forward)
    codex_transaction.write_file(root, root / MANIFEST, manifest, hooks)
    mcp = codex_transaction.render_mcp(policy, *_configuration(root, follow=True), edits, forward)
    if mcp is not None:
        _read(root, CONFIG)
        managed_paths.write_bytes(root, root / CONFIG, mcp)
    if not forward:
        for entry in writes:
            codex_transaction.write_file(root, *entry)


def _projected_changes(pending: tuple) -> list[str]:
    return [label for value, label in zip(pending, ("Codex Hook 版本与接入文件", "Codex Hook 注册", "Codex MCP 连接"))
            if value]


def _outcome(target: AdapterTarget, plan: dict, *, applied: bool) -> AdapterResult:
    changes = plan["changes"]
    needs_reload = any(change in changes for change in ("Codex MCP 连接", "Codex Hook 注册"))
    written = "配置已写入，重新载入 Codex 后生效。" if needs_reload else ""
    # A plan of an earlier release knows no reason.
    message = " ".join(filter(None, (written, plan.get("unswitched")))) if applied else ""
    return _result(target, changed=bool(changes), changes=changes, kept=plan["kept"], message=message,
                   provider=plan["provider"], transport=plan["transport"], hook_version=plan["release"],
                   needs_reload=applied and needs_reload)


def _operate(target: AdapterTarget, action: AdapterAction, phase: AdapterPhase,
             operation: str, state: dict) -> AdapterResult:
    active = state.get("active", [])
    pending = state.get("operation")
    if phase == "preview":
        if pending:
            raise PackageError("codex_operation_pending", "已有未完成的 Codex 接入，请继续操作或撤回。")
        policy = _policy(target)
        plan, _ = _plan(target, action, state, policy)
        plan["changes"] = _projected_changes(_pending(target, plan, policy, verify_restore=True))
        return _outcome(target, plan, applied=False)
    if phase not in {"prepare", "commit", "undo", "finish"} or not operation:
        raise PackageError("codex_operation_invalid", "Codex 变更阶段需要同一操作标识。")
    identity = {"id": operation, "action": action, "target": _selection(target)}
    if pending is not None and pending["identity"] != identity:
        raise PackageError("codex_operation_pending", "此 Codex 配置根有另一项未完成的接入。")
    if pending is None and state.get("last") == identity:
        return _status(target, state)
    if pending is None and phase in {"undo", "finish"}:
        return _status(target, state)
    if pending is None and phase != "prepare":
        raise PackageError("codex_operation_invalid", "没有可提交的 Codex 接入记录，请先预备。")
    physical = list(managed_paths.physical_root(target.root) or ())
    if not physical or Path(physical[0]) != target.root:
        raise PackageError("codex_root_conflict", "Codex 配置根不存在，或与选中的物理目录不符。")
    if pending is not None and pending["root"] != physical:
        raise PackageError("codex_root_conflict", "Codex 配置根已更换，请恢复原目录后再继续。")
    policy = _policy(target)
    if phase == "prepare" and (pending is None or pending["phase"] == "preparing"):
        plan, staged = _plan(target, action, state, policy)
        plan["changes"] = _projected_changes(_pending(target, plan, policy, verify_restore=True))
        if pending is None:
            pending = {"identity": identity, "root": physical, "plan": plan, "phase": "preparing"}
            write_state(target, {"active": active, "operation": pending})
        elif plan != pending["plan"]:
            raise PackageError("codex_recovery_conflict", "预备中断后 Codex 配置发生变化，请撤回后重新预览。")
        codex_transaction.stage(target.root, staged)
        if plan["release"]:
            codex_transaction.check_stage(target.root, OBSERVER, plan["release"])
        pending["phase"] = "prepared"
        write_state(target, {"active": active, "operation": pending})
        return _outcome(target, plan, applied=False)
    plan = pending["plan"]
    if phase == "commit":
        if pending["phase"] not in {"prepared", "committed"}:
            raise PackageError("codex_operation_invalid", "Codex 操作尚未备齐或已经撤回。")
        _publish(target, plan, policy)
        pending["phase"] = "committed"
        write_state(target, {"active": active, "operation": pending})
    elif phase == "undo":
        if pending["phase"] not in {"preparing", "undone"}:
            _publish(target, plan, policy, reverse=True)
        pending["phase"] = "undone"
        write_state(target, {"active": active, "operation": pending})
    elif phase == "finish":
        if pending["phase"] == "committed":
            if any(_pending(target, plan, policy)):
                raise PackageError("codex_recovery_conflict", "Codex 接入尚有变更待提交，请再次执行提交或撤回。")
            if plan["forward"] and plan["changes"]:
                active = plan["active"] if "active" in plan else [*active, *plan["edits"]]
            elif not plan["forward"]:
                active = []
        elif pending["phase"] != "undone":
            raise PackageError("codex_operation_invalid", "请先提交或撤回 Codex 接入。")
        write_state(target, {"active": active, "last": identity})
    return _outcome(target, plan, applied=pending["phase"] == "committed")


def _result(target: AdapterTarget, *, ok: bool = True, **fields) -> AdapterResult:
    return AdapterResult(host="codex", root=target.root, ok=ok, **fields)


def execute(target: AdapterTarget, action: AdapterAction, phase: AdapterPhase = "preview",
            operation: str = "") -> AdapterResult:
    """Inspect, stage, publish, undo, or finish the named operation for one selected root."""
    try:
        if target.host != "codex":
            raise PackageError("wrong_host", "Codex 接入需要选定 Codex 配置根。")
        if action not in {"status", "connect", "disconnect", "detach", "repair"}:
            raise PackageError("codex_operation_invalid", "无法识别 Codex 接入操作。")
        state = read_state(target)
        if action == "status":
            return _status(target, state)
        return _operate(target, action, phase, operation, state)
    except PackageError as exc:
        return _result(target, ok=False, reason=exc.reason, message=str(exc))
    except (KeyError, IndexError, TypeError):
        return _result(target, ok=False, reason="codex_state_invalid", message="Codex 接入恢复记录或配置结构无效。")
    except ValueError:
        return _result(target, ok=False, reason="codex_adapter_error", message="Codex 接入的路径或配置值无效。")
    except (OSError, RuntimeError) as exc:
        return _result(target, ok=False, reason="codex_adapter_error", message=str(exc))

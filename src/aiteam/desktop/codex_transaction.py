"""Codex field journals and reversible edits under one physical root."""

from __future__ import annotations

import base64
import json
import stat
from collections.abc import Iterable
from pathlib import Path

from aiteam.desktop import codex_registration
from aiteam.desktop.layout import PackageError
from aiteam.hooks import hook_versions
from aiteam.services import codex_receipt, managed_paths


def _conflict(path: Path | str) -> PackageError:
    return PackageError("codex_recovery_conflict", f"Codex {path} 已改动或无法核实。请核对原配置后再试。")


def _local_path(root: Path, name: str) -> Path:
    path = Path(name)
    parts = path.parts
    observer = len(parts) == 3 and parts[:2] == ("hooks", "ai-team-os-observer")
    role = len(parts) == 2 and parts[0] == "agents" and path.suffix == ".toml"
    entry = observer and (path.suffix in {".py", ".sh"} or path.name in {
        hook_versions.CURRENT, ".aiteam-codex-install.json",
    })
    if ".." in parts or not (role or entry or path == Path("bin/aiteam-http-headers.py")):
        raise PackageError("codex_state_invalid", "Codex 恢复记录包含无法核实的文件位置。")
    return root / path


def _file_bytes(root: Path, path: Path) -> bytes | None:
    seen = managed_paths.inspect(root, path)
    if seen.kind not in ("absent", "file"):
        raise _conflict(path.name)
    return seen.data if seen.kind == "file" else None


def _encoded(data: bytes | None) -> str | None:
    return base64.b64encode(data).decode("ascii") if data is not None else None


def _decoded(data: str | None) -> bytes | None:
    return base64.b64decode(data, validate=True) if data is not None else None


def file_changes(root: Path, files: Iterable[tuple[Path, bytes]], *, exclude: dict[Path, bytes]) -> dict:
    changes = {}
    for path, content in files:
        if path in exclude:
            continue
        name = path.relative_to(root).as_posix()
        before = _file_bytes(root, _local_path(root, name))
        if before == content:
            continue
        mode = stat.S_IMODE(path.stat().st_mode) if before is not None else 0o600
        changes[name] = {"before": _encoded(before), "after": _encoded(content), "mode": mode}
    return changes


def _collapse(edits: Iterable[dict], *, repaired_files: bool = False) -> dict:
    result = {}
    for section in edits:
        for key, change in section.items():
            prior = result.get(key)
            if prior is not None and prior["after"] != change["before"]:
                if repaired_files and change["before"] is None and change["after"] == prior["after"]:
                    continue
                raise PackageError("codex_state_invalid", "Codex 接入记录中的两次变更无法衔接。")
            result[key] = {**change, "before": prior["before"]} if prior is not None else change.copy()
    return result


def _directions(edits: list[dict], forward: bool) -> tuple:
    return (edits, "before", "after") if forward else (reversed(edits), "after", "before")


def manifest_document(raw: bytes | None) -> dict:
    """The registration file as an object; one that is not there registers nothing."""
    try:
        document = json.loads(raw) if raw is not None else {}
    except (UnicodeError, ValueError) as exc:
        raise PackageError("codex_hooks_invalid", "Codex hooks.json 无法解析。") from exc
    if not isinstance(document, dict) or not isinstance(document.get("hooks", {}), dict):
        raise PackageError("codex_hooks_invalid", "Codex hooks.json 的结构无效。")
    return document


def manifest_bytes(raw: bytes | None, document: dict) -> bytes | None:
    """``document`` written out, or the file as it is when that is what it holds."""
    if manifest_document(raw) == document:
        return raw
    return (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode()


def registration_edit(before: bytes | None, after: bytes | None) -> dict:
    """The part of an edit that changes the registration file: position by position, and whole.

    The whole file is what the edit puts back while nobody else has written to it since.
    """
    return {"registration": codex_registration.journal(manifest_document(before), manifest_document(after)),
            "manifest": {"before": _encoded(before), "after": _encoded(after)}}


def _turned(raw: bytes | None, edit: dict, forward: bool) -> bytes | None:
    current, desired = ("before", "after") if forward else ("after", "before")
    whole = edit.get("manifest")  # a record of an earlier release has none
    if whole is not None and raw in (_decoded(whole[current]), _decoded(whole[desired])):
        return _decoded(whole[desired])
    document = manifest_document(raw)
    return manifest_bytes(raw, codex_registration.apply(document, edit["registration"], forward=forward))


def rendered_registration(raw: bytes | None, edits: list[dict], forward: bool) -> bytes | None:
    """The registration file with ``edits`` made or taken back; None when there is none then."""
    def perform(data: bytes | None, direction: bool) -> bytes | None:
        for edit in _directions(edits, direction)[0]:
            data = _turned(data, edit, direction)
        return data

    try:
        return perform(raw, forward)
    except PackageError as conflict:
        # After a full disconnect was published, an intermediate package command
        # need no longer be on disk. Verify the already-restored endpoint as a unit.
        try:
            if manifest_document(perform(perform(raw, not forward), forward)) == manifest_document(raw):
                return raw
        except PackageError:
            pass
        raise conflict


def before_calls(raw: bytes | None, active: list[dict]) -> tuple[bytes | None, list[dict], list[dict]]:
    """The registration file as it was before the first edit about Codex calling the service itself.

    Returned with it: the edits of before that one, and the rest. A release that knows
    no calls goes on from there, and can read no record of the rest (``combined``).
    """
    first = next((index for index, edit in enumerate(active)
                  if codex_registration.concerns_calls(edit["registration"])), len(active))
    return rendered_registration(raw, active[first:], False), active[:first], active[first:]


def combined(edits: list[dict], registration: dict) -> dict:
    """One record in place of consecutive ``edits``, whose registrations together come to ``registration``."""
    def changed(section: str) -> dict:
        found = _collapse((edit[section] for edit in edits), repaired_files=section == "files")
        return {key: change for key, change in found.items() if change["before"] != change["after"]}

    return {**edits[0], **registration, "mcp": changed("mcp"), "files": changed("files")}


def _mcp(server: dict, edits: list[dict], forward: bool) -> tuple[dict, set[str]]:
    _, current, desired = _directions(edits, forward)
    changes = _collapse(edit["mcp"] for edit in edits)
    updates, remove = {}, set()
    for key, change in changes.items():
        if key not in codex_receipt.MCP_FIELDS:
            raise PackageError("codex_state_invalid", "Codex 接入记录中含无法核实的 MCP 字段。")
        observed = server.get(key)
        if observed not in (change[current], change[desired]):
            raise _conflict(f"MCP {key}")
        goal = change[desired]
        if goal != observed:
            if goal is None:
                remove.add(key)
            else:
                updates[key] = goal
    if "url" in remove and set(server) - remove:
        raise _conflict("MCP 表（还有用户字段，撤销地址会使配置失效）")
    return updates, remove


def _files(root: Path, edits: list[dict], forward: bool, *, repairing: bool = False) -> list:
    _, current, desired = _directions(edits, forward)
    changes = _collapse((edit["files"] for edit in edits), repaired_files=True)
    writes = []
    for name, change in changes.items():
        path = _local_path(root, name)
        found = _file_bytes(root, path)
        before, after = _decoded(change[current]), _decoded(change[desired])
        if found not in (before, after) and not (repairing and found is None):
            raise _conflict(name)
        if found != after:
            writes.append((path, found, after, change["mode"]))
    return writes


def check_active(root: Path, raw: bytes | None, server: dict, edits: list[dict], *, repairing: bool = False) -> None:
    incomplete = _files(root, edits, True, repairing=repairing)
    if (rendered_registration(raw, edits, True) != raw or any(_mcp(server, edits, True))
            or (incomplete and not repairing)):
        raise _conflict("接入状态")


def _source_mcp_removal(server: dict, edits: list[dict], receipt: dict) -> dict:
    changes = _collapse(edit["mcp"] for edit in edits)
    helper = "http_headers_helper"
    if not changes.get(helper, {}).get("before"):
        return {}  # The desktop adapter never took over this source MCP entry.
    installed, prior = receipt.get("mcp_installed", {}), receipt.get("mcp_before", {})
    if installed.get(helper) != changes[helper]["before"]:
        raise _conflict(f"MCP {helper}")
    removal = {helper: {"before": None, "after": installed[helper]}}
    for key in ("url", "startup_timeout_sec"):
        if key not in installed or prior.get(key, {}).get("present") is not False:
            continue
        source_value = changes[key]["before"] if key in changes else server.get(key)
        if key == "startup_timeout_sec" and key not in changes and source_value != installed[key]:
            continue  # The user owns the timeout currently on disk.
        if source_value != installed[key]:
            raise _conflict(f"MCP {key}")
        removal[key] = {"before": None, "after": source_value}
    return removal


def detach_edits(raw: bytes | None, server: dict, active: list[dict], receipt: dict, observer: Path) -> list[dict]:
    """Extend the journal's original endpoint with a removal of the taken-over source."""
    files = _collapse((edit["files"] for edit in active), repaired_files=True)
    restored = rendered_registration(raw, active, False)
    document = manifest_document(restored)
    registration = codex_registration.source_removal(document, [edit["registration"] for edit in active])
    without = manifest_bytes(restored, codex_registration.apply(document, registration, forward=False))
    mcp = _source_mcp_removal(server, active, receipt)
    removal = {
        "registration": registration,
        "manifest": {"before": _encoded(without), "after": _encoded(restored)},
        "mcp": mcp,
        "mcp_table_present": not mcp and active[0].get("mcp_table_present", False),
        "files": {
            name: {**change, "before": None, "after": change["before"]}
            for name, change in files.items()
            if change["before"] is not None and Path(name).parent == observer
        },
    }
    return [removal, *active]


def render_mcp(policy: dict, text: str, server: dict, edits: list[dict], forward: bool) -> bytes | None:
    updates, remove = _mcp(server, edits, forward)
    if updates or remove:
        keep_empty = not forward and edits[0].get("mcp_table_present", False)
        return policy["edit_mcp_config"](text, updates, remove, keep_empty=keep_empty).encode()
    return None


def file_writes(root: Path, edits: list[dict], forward: bool, policy: dict, *,
                retain_stubs: bool = False) -> list[tuple[Path, bytes | None, bytes | None, int]]:
    def restore_order(entry: tuple[Path, bytes | None, bytes | None, int]) -> int:
        path = entry[0]
        if path.name == ".aiteam-codex-install.json":
            return 3
        if path.name == hook_versions.CURRENT:
            return 2
        # A flat reader can import the sibling bootstrap by path.
        return 0 if "session_bootstrap" in path.name else 1

    writes = _files(root, edits, forward)
    if retain_stubs:
        writes = [entry for entry in writes if not (
            entry[2] is None and entry[0].parent.name == "ai-team-os-observer"
            and hook_versions.stub_at(root, entry[0])
        )]
    if forward:
        return sorted(writes, key=lambda entry: policy["hook_write_order"](root, entry[0], entry[1]))
    return sorted(writes, key=restore_order)


def write_file(root: Path, path: Path, observed: bytes | None, content: bytes | None, mode: int | None = None) -> None:
    latest = _file_bytes(root, path)
    if latest == content:
        return
    if latest != observed:
        raise _conflict(path.name)
    if content is None:
        managed_paths.unlink(root, path, missing_ok=True)
    elif path.name == hook_versions.CURRENT:
        name = content.decode("ascii").removesuffix("\n")
        if content.endswith(b"\n"):
            hook_versions.switch(root, path.parent, name)
        else:
            check_stage(root, path.parent.relative_to(root), name)
            managed_paths.write_bytes(root, path, content, mode=mode)
    else:
        managed_paths.write_bytes(root, path, content, mode=mode)


def stage(root: Path, files: dict[Path, bytes]) -> None:
    for path, content in files.items():
        found = _file_bytes(root, path)
        if found is None:
            managed_paths.write_bytes(root, path, content)
        elif found != content:
            raise _conflict(path.name)


def check_stage(root: Path, observer: Path, name: str) -> None:
    # A completed version may already exist from an earlier staged operation.
    version = hook_versions.read_manifest(root, root / observer, name)
    if version is None:
        raise _conflict("Hook 发布版本")
    version_dir = root / observer / hook_versions.VERSIONS / name
    for filename, digest in version.files.items():
        data = _file_bytes(root, version_dir / filename)
        if data is None or hook_versions.sha256(data) != digest:
            raise _conflict(f"Hook 发布版本中的 {filename}")


def restored_file(root: Path, edits: list[dict], file: Path) -> bytes | None:
    """The bytes a disconnect would restore, or the unchanged on-disk file."""
    planned = _collapse((edit["files"] for edit in edits), repaired_files=True).get(file.as_posix())
    return _decoded(planned["before"]) if planned is not None else _file_bytes(root, root / file)


def recorded_file(edits: list[dict], file: Path) -> bytes | None:
    """The latest managed bytes in the program's durable record."""
    planned = _collapse((edit["files"] for edit in edits), repaired_files=True).get(file.as_posix())
    return _decoded(planned["after"]) if planned is not None else None

"""The Codex adapter's install receipt: the one place that decides whether a receipt can be used.

Design §10.4 B: which hook copies, role files and MCP fields are the adapter's is read
from the receipt alone, and a receipt that cannot be used (too large, not JSON, an
unknown schema, any ownership field malformed) is no receipt: it proves nothing. The
adapter (``scripts/codex_adapter.py``, which loads this file by path) and E13
(``notices/detectors/codex_copies.py``) both take :func:`parse`'s answer and only map
it; neither checks a receipt on its own, so the same bytes never mean two things.

Standard library only: the adapter runs from a source checkout before, or without,
the aiteam package being importable.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path

MAX_BYTES = 256 * 1024
_MAX_ENTRIES = 256
_SHA256 = re.compile(r"[0-9a-f]{64}")
_HOOKS = (".py", ".sh")
_ROLES = (".toml",)
MCP_FIELDS = frozenset({"url", "http_headers_helper", "startup_timeout_sec"})


def _mcp_value(key: str, value: object) -> bool:
    if key == "startup_timeout_sec":
        return (type(value) is int and value >= 0) or (
            type(value) is float and math.isfinite(value) and value >= 0
        )
    return isinstance(value, str) and bool(value) and "\0" not in value


def _mcp_records(before: object, installed: object) -> bool:
    if not (isinstance(before, dict) and isinstance(installed, dict)
            and before.keys() <= MCP_FIELDS and installed.keys() <= MCP_FIELDS):
        return False
    return all(_mcp_value(key, value) for key, value in installed.items()) and all(
        isinstance(prior, dict) and set(prior) == {"present", "value"}
        and type(prior["present"]) is bool
        and (_mcp_value(key, prior["value"]) if prior["present"] else prior["value"] is None)
        for key, prior in before.items()
    )


def _file_name(name: object, suffixes: tuple[str, ...]) -> bool:
    return (isinstance(name, str) and bool(name) and Path(name).name == name and "\\" not in name
            and Path(name).suffix in suffixes)


def _digests(value: object, suffixes: tuple[str, ...]) -> bool:
    """{file name: sha256}, at most ``_MAX_ENTRIES`` of them."""
    return isinstance(value, dict) and len(value) <= _MAX_ENTRIES and all(
        _file_name(name, suffixes) and isinstance(digest, str) and _SHA256.fullmatch(digest)
        for name, digest in value.items())


def problem(value: object) -> str:
    """Why a parsed receipt cannot be used, "" when it can: every field ownership is read from."""
    if not isinstance(value, dict):
        return "不是 JSON 对象"
    if value.get("schema") != 1:
        return "版本不认识（schema 不是 1）"
    files, retired = value.get("files"), value.get("retired_files", [])
    if not (isinstance(files, list) and files and isinstance(retired, list)
            and len(files) <= _MAX_ENTRIES and len(retired) <= _MAX_ENTRIES
            and all(_file_name(name, _HOOKS) for name in (*files, *retired))):
        return "文件或退役记录不是有效的文件名列表"
    if len({*files, *retired}) != len(files) + len(retired):
        return "文件与退役记录有重名"
    hashes, retired_hashes = value.get("sha256"), value.get("retired_sha256", {})
    if not (_digests(hashes, _HOOKS) and _digests(retired_hashes, _HOOKS)):
        return "摘要记录结构无效"
    if any(name not in hashes for name in files) or any(name not in retired_hashes for name in retired):
        return "有文件没有记录摘要"
    roles, retired_roles = value.get("agents", {}), value.get("retired_agents", {})
    if not (_digests(roles, _ROLES) and _digests(retired_roles, _ROLES)) or set(roles) & set(retired_roles):
        return "角色记录结构无效"
    provider = value.get("provider", "source")
    if provider not in ("source", "package"):
        return "安装来源无效"
    if provider == "package":
        root = value.get("program_root")
        if not isinstance(root, str) or "\0" in root or not Path(root).is_absolute() or "repo_root" in value:
            return "桌面程序位置无效"
    if not _mcp_records(value.get("mcp_before", {}), value.get("mcp_installed", {})):
        return "MCP 记录结构无效"
    helper = value.get("helper_sha256")
    return "" if helper is None or (isinstance(helper, str) and _SHA256.fullmatch(helper)) else "helper 摘要无效"


def parse(raw: bytes) -> tuple[dict, str]:
    """(the receipt, "") when ``raw`` is a usable receipt; ({}, why) otherwise: no receipt at all."""
    if len(raw) > MAX_BYTES:
        return {}, f"超过 {MAX_BYTES} 字节"
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        return {}, f"不是合法 JSON（{exc}）"
    why = problem(value)
    return ({}, why) if why else (value, "")

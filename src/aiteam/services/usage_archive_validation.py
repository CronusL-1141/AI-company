"""Version 1 usage archive validation shared by the reader and writer."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from typing import Any

from aiteam.services.codex_local_usage import unique_object
from aiteam.types import TOKEN_LAYERS, HarnessId, PricingUsageTransferRow
from aiteam.usage_tally import USAGE_BUCKET_SECONDS

FORMAT = "aiteam-usage"
VERSION = 1
COLUMNS = tuple(PricingUsageTransferRow.model_fields)
_SUM_FIELDS = (*TOKEN_LAYERS, "amount_pico_usd", "priced_requests")
_METADATA_FIELDS = {"exported_at", "app_version", "computer", "projects", "first_catalog", "pending_requests"}
_MAX_INTEGER = (1 << 63) - 1
_MAX_EPOCH = 253_402_300_799  # 9999-12-31 23:59:59 UTC
_MAX_ROWS = 1_000_000  # Bound the fully validated rows and the set of their keys in memory.
_SHA256 = re.compile(r"[0-9a-f]{64}")
_CONTROL_OR_SURROGATE = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")
_PRIVATE_LABEL = re.compile(
    r"(?:^|[\s(\[{])(?:~?[\\/]|[A-Za-z]:[\\/])|[\\/](?:users|home)[\\/]|@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b",
    re.IGNORECASE,
)
_EXPLICIT_PATH = re.compile(r"^\s*(?:\.{1,2}[\\/]|file:)", re.IGNORECASE)
_IDENTIFIER_SEPARATOR = re.compile(r"[:/\\]")


class ArchiveError(ValueError):
    """A static usage transfer diagnostic safe to show to the user."""

    def __init__(self, reason: str = "incomplete") -> None:
        self.reason = reason
        super().__init__({
            "not_usage": "不是用量文件",
            "incomplete": "文件不完整",
            "newer": "来自更新的版本，先升级本机",
        }[reason])


def _invalid_constant(_name: str) -> None:
    raise ArchiveError()


def decode_json(line: bytes) -> Any:
    return json.loads(
        line.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=_invalid_constant,
    )


def decode_header(line: bytes) -> dict[str, Any]:
    try:
        header = decode_json(line)
    except (ValueError, RecursionError):
        indication = json.dumps(FORMAT).encode("ascii")
        raise ArchiveError("incomplete" if indication in line else "not_usage") from None
    if not isinstance(header, dict) or header.get("format") != FORMAT:
        raise ArchiveError("not_usage")
    version = header.get("version")
    if type(version) is int and version > VERSION:
        raise ArchiveError("newer")
    if type(version) is not int or version != VERSION:
        raise ArchiveError()
    columns = header.get("columns")
    if not isinstance(columns, list) or any(
        not isinstance(col, str) or not col or _CONTROL_OR_SURROGATE.search(col) for col in columns
    ):
        raise ArchiveError()
    if len(set(columns)) != len(columns) or not set(COLUMNS).issubset(columns):
        raise ArchiveError()
    if "rows_sha256" in header:
        _sha256(header["rows_sha256"])
    return {**header, **validate_metadata(header)}


def _text(value: object, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (
        not allow_empty and not value.strip()
    ) or _CONTROL_OR_SURROGATE.search(value) or _PRIVATE_LABEL.search(value):
        raise ArchiveError()
    return value


def portable_label(value: str, kind: str, *, key: bool = False) -> str:
    """Replace private text with a stable alias. Keys keep blanks and reserve the alias prefix."""
    prefix = f"{kind}-"
    try:
        label = _text(value, allow_empty=key)
    except ArchiveError:
        label = None
    if label is None or (key and _EXPLICIT_PATH.match(label)):
        digest = hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()
        return prefix + (digest if key else digest[:12])
    if key and label.startswith(prefix):
        return f"{prefix}label-{label}"
    return label


def _identifier(value: object) -> None:
    if _IDENTIFIER_SEPARATOR.search(_text(value)):
        raise ArchiveError()


def _sha256(value: object) -> str:
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise ArchiveError()
    return value


def _utc_iso(value: object) -> str:
    text = _text(value)
    if len(text) <= 10 or text[10] not in "T ":
        raise ArchiveError()
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        raise ArchiveError() from None
    if moment.tzinfo is not UTC:
        raise ArchiveError()
    # Keep the exporting machine's original timestamp serialization.
    return text


def _count(value: object, *, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value <= _MAX_INTEGER:
        raise ArchiveError()
    return value


def _optional_count(value: object) -> int | None:
    return None if value is None else _count(value)


def _projects(value: object) -> list[dict[str, str]]:
    if not isinstance(value, list):
        raise ArchiveError()
    projects = []
    seen: set[str] = set()
    for project in value:
        if not isinstance(project, dict):
            raise ArchiveError()
        project_id = _text(project.get("id"))
        if project_id in seen:
            raise ArchiveError()
        seen.add(project_id)
        projects.append({"id": project_id, "name": _text(project.get("name"))})
    return projects


def _first_catalog(value: object) -> dict[str, str] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ArchiveError()
    return {"version": _text(value.get("version")), "in_use_from": _utc_iso(value.get("in_use_from"))}


def validate_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """Check and copy only the portable fields, also in nested metadata."""
    if not isinstance(metadata, dict) or not _METADATA_FIELDS <= metadata.keys():
        raise ArchiveError()
    computer = metadata["computer"]
    if not isinstance(computer, dict):
        raise ArchiveError()
    return {
        "exported_at": _utc_iso(metadata["exported_at"]),
        "app_version": _text(metadata["app_version"]),
        "computer": {"id": _sha256(computer.get("id")), "name": _text(computer.get("name"))},
        "projects": _projects(metadata["projects"]),
        "first_catalog": _first_catalog(metadata["first_catalog"]),
        "claude_first_catalog": _first_catalog(metadata.get("claude_first_catalog")),
        "pending_requests": _count(metadata["pending_requests"]),
        "omitted_requests": _count(metadata.get("omitted_requests", 0)),
    }


def _check_prices(row: PricingUsageTransferRow) -> None:
    amount = _optional_count(row.amount_pico_usd)
    priced = _optional_count(row.priced_requests)
    assumed = _optional_count(row.assumed_tier_requests)
    if priced is None:
        if amount is not None or assumed is not None:
            raise ArchiveError()
        return
    if assumed is None or not assumed <= priced <= row.requests or (amount is not None) != (priced > 0):
        raise ArchiveError()


def _validate_row(row: PricingUsageTransferRow, project_count: int) -> None:
    if not isinstance(row, PricingUsageTransferRow) or row.harness not in (HarnessId.CLAUDE_CODE, HarnessId.CODEX):
        raise ArchiveError()
    _identifier(row.session)
    if row.agent is not None:
        if row.harness == HarnessId.CODEX:
            raise ArchiveError()
        _identifier(row.agent)
    if _count(row.bucket) > _MAX_EPOCH or row.bucket % USAGE_BUCKET_SECONDS:
        raise ArchiveError()
    _text(row.model, allow_empty=True)
    _text(row.tier, allow_empty=True)
    for name in TOKEN_LAYERS:
        _optional_count(getattr(row, name))
    _count(row.requests, minimum=1)
    _check_prices(row)
    if row.project is not None and _count(row.project) >= project_count:
        raise ArchiveError()
    _utc_iso(row.measured_at)


class ArchiveTotals:
    """Check full row keys and calculate the per-harness totals in one pass."""

    def __init__(self, project_count: int) -> None:
        self.by_harness: dict[str, dict[str, int | None]] = {}
        self._seen: set[tuple[str, str, str | None, int, str, str]] = set()
        self._project_count = project_count

    def add(self, row: PricingUsageTransferRow) -> None:
        _validate_row(row, self._project_count)
        key = (row.harness, row.session, row.agent, row.bucket, row.model, row.tier)
        if len(self._seen) >= _MAX_ROWS or key in self._seen:
            raise ArchiveError()
        self._seen.add(key)

        totals = self.by_harness.get(row.harness)
        if totals is None:
            totals = {"rows": 0, "requests": 0, **dict.fromkeys(_SUM_FIELDS)}
            self.by_harness[row.harness] = totals
        totals["rows"] = (totals["rows"] or 0) + 1
        totals["requests"] = (totals["requests"] or 0) + row.requests
        for name in _SUM_FIELDS:
            value = getattr(row, name)
            if value is not None:
                totals[name] = (totals[name] or 0) + value

    def check(self, advertised: object) -> None:
        if not isinstance(advertised, dict) or advertised.keys() != self.by_harness.keys():
            raise ArchiveError()
        for harness, totals in self.by_harness.items():
            declared = advertised[harness]
            if not isinstance(declared, dict) or not totals.keys() <= declared.keys():
                raise ArchiveError()
            for name, value in totals.items():
                if type(declared[name]) is not type(value) or declared[name] != value:
                    raise ArchiveError()

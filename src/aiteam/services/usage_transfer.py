"""Offline usage transfer. File encoding and validation run in the command process."""

from __future__ import annotations

import asyncio
import hashlib
import re
import socket
from pathlib import Path
from tempfile import TemporaryFile

from aiteam import __version__
from aiteam.clock import utc_now
from aiteam.services.usage_archive import ArchiveWriter, read_archive
from aiteam.services.usage_archive_validation import portable_label
from aiteam.storage import usage_imports
from aiteam.storage.connection import get_session
from aiteam.storage.usage_export import export_metadata, export_rows
from aiteam.sync import node
from aiteam.text_safety import clean_text
from aiteam.types import UsageImportChange, UsageImportItem, UsageImportResult


class InvalidNameError(ValueError):
    reason = "invalid_name"


def _computer() -> dict[str, str]:
    name = socket.gethostname().strip() or "computer"
    identity = node.hardware_uuid() or name
    return {"id": hashlib.sha256(identity.encode("utf-8")).hexdigest(), "name": portable_label(name, "computer")}


class ProjectionInProgressError(ValueError):
    reason = "updating"


async def _export_snapshot(db_url: str, path: Path, computer: dict[str, str]) -> dict:
    with TemporaryFile(mode="w+b") as body:
        async with get_session(db_url) as session:
            metadata = await export_metadata(session)
            for project in metadata["projects"]:
                project["name"] = portable_label(project["name"], "project")
            writer = ArchiveWriter(body, {
                **metadata, "computer": computer, "exported_at": utc_now().isoformat(), "app_version": __version__,
            })
            async for row in export_rows(session, metadata["projects"]):
                # The recorder commits the charges just before it projects the corresponding usage.
                if (row.priced_requests or 0) > row.requests:
                    raise ProjectionInProgressError("用量和金额正在更新，请稍后重新导出")
                model = portable_label(row.model, "model-private", key=True)
                if model != row.model:
                    row = row.model_copy(update={"model": model})
                writer.add(row)
        return writer.publish(path)


async def export_usage(db_url: str, output: Path | None = None) -> dict:
    """Publish a consistent snapshot. Retry the gap between the recorder's two commits."""
    computer = _computer()
    # Keep even four-byte characters plus the prefix, date and suffix under 255 bytes.
    safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", computer["name"])[:50].rstrip(" .") or "computer"
    filename = f"aiteam-usage-{safe_name}-{utc_now().astimezone().date().isoformat()}.jsonl.gz"
    path = (output or Path(filename)).expanduser().absolute()
    for attempt in range(3):
        try:
            header = await _export_snapshot(db_url, path, computer)
            return {
                "path": str(path), "filename": filename, "omitted_requests": header["omitted_requests"],
                "requests": sum(group["requests"] for group in header["totals"].values()),
            }
        except ProjectionInProgressError:
            if attempt == 2:
                raise
            await asyncio.sleep(0.25 * (attempt + 1))


async def import_usage(db_url: str, path: Path, *, name: str | None = None) -> UsageImportResult:
    """Validate the entire input before opening the first write transaction."""
    archive = read_archive(path)
    return await usage_imports.install(db_url, archive, _label(name) if name is not None else None)


async def list_imports(db_url: str) -> list[UsageImportItem]:
    return await usage_imports.list_imports(db_url)


async def remove_import(db_url: str, computer_id: str) -> UsageImportItem:
    return await usage_imports.remove_import(db_url, computer_id)


def _label(value: str) -> str:
    label = clean_text(value).strip()
    if not label or len(label) > 255 or not label.isprintable():
        raise InvalidNameError("请输入 1 到 255 个字符的电脑名称")
    return label


async def update_import(db_url: str, computer_id: str, change: UsageImportChange) -> UsageImportItem:
    if change.name is not None:
        change = change.model_copy(update={"name": _label(change.name)})
    return await usage_imports.update_import(db_url, computer_id, change)

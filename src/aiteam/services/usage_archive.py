"""Read and write the portable usage ledger. Call from the transfer command process."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import zlib
from collections.abc import Iterable, Iterator
from operator import attrgetter, itemgetter
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from typing import BinaryIO

from aiteam.services.usage_archive_validation import (
    COLUMNS,
    FORMAT,
    VERSION,
    ArchiveError,
    ArchiveTotals,
    decode_header,
    decode_json,
    validate_metadata,
)
from aiteam.types import PricingUsageTransferFile, PricingUsageTransferRow

_wire_values = attrgetter(*COLUMNS)
_GZIP_MAGIC = b"\x1f\x8b"
_MAX_ARCHIVE_BYTES = 256 * 1024 * 1024  # Both the uploaded file and the expanded JSON Lines.
_MAX_LINE_BYTES = 8 * 1024 * 1024


def _json_line(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


def _check_budget(line: bytes, size: int) -> None:
    if len(line) > _MAX_LINE_BYTES or size > _MAX_ARCHIVE_BYTES:
        raise ArchiveError()


def _bounded_lines(stream: BinaryIO) -> Iterator[bytes]:
    size = 0
    while line := stream.readline(min(_MAX_LINE_BYTES, _MAX_ARCHIVE_BYTES - size) + 1):
        size += len(line)
        _check_budget(line, size)
        yield line


def _publish_gzip(path: Path, header: bytes, body: BinaryIO) -> None:
    with TemporaryDirectory(dir=path.parent, prefix=".usage-archive-") as staging:
        pending = Path(staging) / "archive"
        with pending.open("wb") as output, gzip.GzipFile(
            filename="", mode="wb", fileobj=output, mtime=0, compresslevel=6,
        ) as compressed:
            compressed.write(header)
            shutil.copyfileobj(body, compressed)
        if pending.stat().st_size > _MAX_ARCHIVE_BYTES:
            raise ArchiveError()
        if path.is_file():
            with path.open("rb") as existing:
                if existing.read(16) == b"SQLite format 3\x00":
                    raise ValueError("输出文件不能覆盖 SQLite 数据库")
        pending.replace(path)


class ArchiveWriter:
    """Stage the body while counting. Compression happens after the read transaction closes."""

    def __init__(self, body: BinaryIO, metadata: dict) -> None:
        self._metadata = validate_metadata(metadata)
        self._body = body
        self._totals = ArchiveTotals(len(self._metadata["projects"]))
        self._digest = hashlib.sha256()

    def add(self, row: PricingUsageTransferRow) -> None:
        self._totals.add(row)
        line = _json_line(_wire_values(row))
        _check_budget(line, self._body.tell() + len(line))
        self._digest.update(line)
        self._body.write(line)

    def publish(self, path: Path) -> dict:
        header = {
            "format": FORMAT,
            "version": VERSION,
            **self._metadata,
            "columns": list(COLUMNS),
            "totals": self._totals.by_harness,
            "rows_sha256": self._digest.hexdigest(),
        }
        first_line = _json_line(header)
        _check_budget(first_line, len(first_line) + self._body.tell())
        self._body.seek(0)
        _publish_gzip(path, first_line, self._body)
        return header


def write_archive(path: Path, metadata: dict, rows: Iterable[PricingUsageTransferRow]) -> dict:
    """Publish a gzip file with a complete first-line header and return that header."""
    with TemporaryFile(mode="w+b") as body:
        writer = ArchiveWriter(body, metadata)
        for row in rows:
            writer.add(row)
        return writer.publish(path)


def _read_lines(stream: BinaryIO) -> PricingUsageTransferFile:
    lines = _bounded_lines(stream)
    first_line = next(lines, b"")
    header = decode_header(first_line)
    digest = hashlib.sha256(first_line)
    rows_digest = hashlib.sha256() if "rows_sha256" in header else None
    columns = header["columns"]
    column_positions = {name: index for index, name in enumerate(columns)}
    known_values = itemgetter(*(column_positions[name] for name in COLUMNS))
    totals = ArchiveTotals(len(header["projects"]))
    rows = []
    for line in lines:
        values = decode_json(line)
        if not isinstance(values, list) or len(values) != len(columns):
            raise ArchiveError()
        row = PricingUsageTransferRow.model_validate(dict(zip(COLUMNS, known_values(values), strict=True)))
        totals.add(row)
        digest.update(line)
        if rows_digest is not None:
            # Use known columns in version 1 order so an added column does not break the checksum.
            rows_digest.update(_json_line(_wire_values(row)))
        rows.append(row)
    totals.check(header.get("totals"))
    if rows_digest is not None and rows_digest.hexdigest() != header["rows_sha256"]:
        raise ArchiveError()
    return PricingUsageTransferFile(
        computer=header["computer"], exported_at=header["exported_at"], projects=header["projects"],
        first_catalog=header["first_catalog"], claude_first_catalog=header["claude_first_catalog"],
        rows=rows, digest=digest.hexdigest(),
    )


def read_archive(path: Path) -> PricingUsageTransferFile:
    """Read and validate a gzip or plain UTF-8 file before exposing any rows."""
    with path.open("rb") as raw:
        try:
            if os.fstat(raw.fileno()).st_size > _MAX_ARCHIVE_BYTES:
                raise ArchiveError()
            if raw.peek(2).startswith(_GZIP_MAGIC):
                with gzip.GzipFile(fileobj=raw) as stream:
                    return _read_lines(stream)
            return _read_lines(raw)
        except ArchiveError:
            raise
        except (EOFError, gzip.BadGzipFile, RecursionError, ValueError, zlib.error):
            raise ArchiveError() from None

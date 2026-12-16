"""Usage transfer files cross the filesystem at the codec's public entry points."""

import gzip
import json

import pytest

from aiteam import types

_EXPORTED_AT = "2026-01-02T03:04:05Z"
_MEASURED_AT = "2026-01-01T03:04:05+00:00"


def _metadata():
    return {
        "exported_at": _EXPORTED_AT,
        "app_version": "1.0.0",
        "computer": {"id": "a" * 64, "name": "书房"},
        "projects": [{"id": "project-one", "name": "示例"}],
        "first_catalog": {"version": "2026-01", "in_use_from": _MEASURED_AT},
        "pending_requests": 1,
    }


def _codex_row():
    return types.PricingUsageTransferRow(
        harness="codex", session="thread-1", agent=None, bucket=1800,
        model="", tier="normal", input_tokens=4, output_tokens=7,
        cache_creation_tokens=None, cache_read_tokens=0, requests=3, amount_pico_usd=999_999_999_999,
        priced_requests=2, assumed_tier_requests=1, project=0, measured_at=_MEASURED_AT,
    )


def _claude_row():
    return types.PricingUsageTransferRow(
        harness="claude-code", session="sid-示例", agent="worker-1", bucket=1800,
        model="example", tier="", input_tokens=None, output_tokens=0,
        cache_creation_tokens=0, cache_read_tokens=3, requests=1, amount_pico_usd=None,
        priced_requests=None, assumed_tier_requests=None, project=None, measured_at=_MEASURED_AT,
    )


def test_portable_gzip_records_keep_exact_totals_and_distinguish_null_from_zero(tmp_path):
    # Given a priced cell, a second model in the same time slot, and an unpriced host.
    from aiteam.services.usage_archive import read_archive, write_archive

    second = _codex_row().model_copy(update=dict(model="example", amount_pico_usd=1, cache_read_tokens=None))
    rows = [_codex_row(), second, _claude_row()]
    path = tmp_path / "usage.data"

    # When one export is reopened from disk.
    header = write_archive(path, _metadata(), iter(rows))
    persisted = read_archive(path)
    first_line, *cell_lines = gzip.decompress(path.read_bytes()).decode().splitlines()

    # Then the wire rows, metadata, and independently worked sums agree.
    assert json.loads(first_line) == header
    assert persisted.computer == header["computer"] and persisted.first_catalog == header["first_catalog"]
    assert (header["format"], header["version"]) == ("aiteam-usage", 1)
    assert header["computer"]["name"] == "书房"
    assert header["totals"] == {
        "codex": {
            "rows": 2, "requests": 6, "input_tokens": 8, "output_tokens": 14,
            "cache_creation_tokens": None, "cache_read_tokens": 0,
            "amount_pico_usd": 1_000_000_000_000, "priced_requests": 4,
        },
        "claude-code": {
            "rows": 1, "requests": 1, "input_tokens": None, "output_tokens": 0,
            "cache_creation_tokens": 0, "cache_read_tokens": 3,
            "amount_pico_usd": None, "priced_requests": None,
        },
    }
    assert persisted.rows == rows
    assert [r.model_dump() for r in rows] == [dict(zip(header["columns"], json.loads(line), strict=True))
                                              for line in cell_lines]


def _wire(value):
    if isinstance(value, types.PricingUsageTransferRow):
        return [getattr(value, key) for key in types.PricingUsageTransferRow.model_fields]
    return value


def _write_plain(path, header, *rows):
    path.write_text(
        "".join(json.dumps(_wire(value), ensure_ascii=False) + "\n" for value in (header, *rows)),
        encoding="utf-8",
    )


def test_claude_amount_and_first_catalog_round_trip_in_version_one(tmp_path):
    from aiteam.services.usage_archive import read_archive, write_archive

    # Given a priced Claude cell with both harnesses represented in the header.
    metadata = _metadata()
    claude_catalog = {"version": "claude-example", "in_use_from": _EXPORTED_AT}
    metadata["claude_first_catalog"] = {**claude_catalog, "extra": "excluded"}
    claude = _claude_row().model_copy(update=dict(amount_pico_usd=13, priced_requests=1, assumed_tier_requests=0))
    path = tmp_path / "usage"

    # When the file is written and reopened.
    header = write_archive(path, metadata, [_codex_row(), claude])
    saved = read_archive(path)

    # Then each catalog and the exact amount survive in the original format.
    assert header["version"] == 1
    assert header["claude_first_catalog"] == saved.claude_first_catalog == claude_catalog
    assert header["first_catalog"] == saved.first_catalog == metadata["first_catalog"]
    assert header["totals"]["claude-code"]["amount_pico_usd"] == 13
    assert saved.rows == [_codex_row(), claude]

    # A version-one file written before this header field was added still opens.
    del header["claude_first_catalog"]
    _write_plain(path, header, _codex_row(), claude)
    legacy = read_archive(path)
    assert legacy.claude_first_catalog is None
    assert legacy.first_catalog == metadata["first_catalog"]
    assert legacy.rows == saved.rows


def test_plain_file_uses_column_names_and_ignores_future_columns(tmp_path):
    # Given a browser has unpacked the file and a same-version writer adds a column.
    from aiteam.services.usage_archive import read_archive, write_archive

    row = _codex_row()
    compressed = tmp_path / "usage"
    plain = tmp_path / "usage.jsonl.gz"
    header = write_archive(compressed, _metadata(), [row])
    plain.write_bytes(gzip.decompress(compressed.read_bytes()))
    assert read_archive(plain).digest == read_archive(compressed).digest

    # When the uncompressed file also changes the order and includes the new field.
    header["columns"] = ["future", *reversed(header["columns"])]
    header["totals"]["codex"]["future"] = 41
    _write_plain(plain, header, [{"future": True}, *reversed(_wire(row))])

    # Then the known columns still decode and agree with the original checksum.
    assert read_archive(plain).rows == [row]


@pytest.mark.parametrize(("damage", "message"), [
    ("another-file", "不是用量文件"),
    ("truncated-gzip", "文件不完整"),
    ("truncated-json", "文件不完整"),
    ("changed-total", "文件不完整"),
    ("changed-number", "文件不完整"),
    ("new-version", "来自更新的版本，先升级本机"),
    ("duplicate-key", "文件不完整"),
    ("duplicate-column", "文件不完整"),
    ("duplicate-cell", "文件不完整"),
])
def test_unusable_file_has_a_specific_error(tmp_path, damage, message):
    # Given a usage record followed by a file-level defect.
    from aiteam.services.usage_archive import ArchiveError, read_archive, write_archive

    row = _codex_row()
    path = tmp_path / "usage"
    header = write_archive(path, _metadata(), [row])
    if damage == "another-file":
        path.write_bytes(b'{"format":"another-format"}\n')
    elif damage == "truncated-gzip":
        path.write_bytes(path.read_bytes()[:-8])
    elif damage == "truncated-json":
        payload = gzip.decompress(path.read_bytes())
        path.write_bytes(payload[:-8])
    elif damage == "changed-total":
        header["totals"]["codex"]["requests"] += 1
        _write_plain(path, header, row)
    elif damage == "changed-number":
        _write_plain(path, header, row.model_copy(update=dict(bucket=row.bucket + 900)))
    elif damage == "new-version":
        _write_plain(path, {"format": "aiteam-usage", "version": 2})
    elif damage == "duplicate-key":
        payload = gzip.decompress(path.read_bytes())
        path.write_bytes(payload.replace(b'"version":1', b'"version":1,"version":1'))
    elif damage == "duplicate-column":
        header["columns"].append("bucket")
        _write_plain(path, header, (*_wire(row), row.bucket))
    elif damage == "duplicate-cell":
        # A duplicated cell remains invalid even when there is no optional checksum
        # and the advertised totals are adjusted to match the body.
        header.pop("rows_sha256")
        header["totals"]["codex"] = {
            key: None if value is None else value * 2
            for key, value in header["totals"]["codex"].items()
        }
        _write_plain(path, header, row, row)

    # Then the parser reports the defect and exposes no partial result.
    with pytest.raises(ArchiveError, match=message):
        read_archive(path)


@pytest.mark.parametrize("update", [
    pytest.param({"cache_read_tokens": False}, id="boolean-token"),
    pytest.param({"bucket": 1800.0}, id="float-bucket"),
    pytest.param({"bucket": 1801}, id="unaligned-bucket"),
    pytest.param({"output_tokens": -1}, id="negative-token"),
    pytest.param({"input_tokens": 1 << 63}, id="sqlite-overflow"),
    pytest.param({"requests": 0}, id="zero-requests"),
    pytest.param({"priced_requests": 4}, id="more-priced-than-requests"),
    pytest.param({"assumed_tier_requests": 3}, id="more-assumed-than-priced"),
    pytest.param({"amount_pico_usd": None}, id="positive-prices-without-amount"),
    pytest.param({"priced_requests": 0, "assumed_tier_requests": 0}, id="amount-without-priced-requests"),
    pytest.param({"priced_requests": None}, id="partial-price-tuple"),
    pytest.param({"project": 2}, id="unknown-project"),
    pytest.param({"measured_at": "2026-01-01T03:04:05"}, id="naive-time"),
    pytest.param({"measured_at": "2026-01-01T03:04:05+02:00"}, id="non-utc-time"),
    pytest.param({"session": "claude-code:sid"}, id="source-prefix"),
    pytest.param({"session": "a/b"}, id="session-separator"),
    pytest.param({"session": "a\\b"}, id="session-windows-separator"),
    pytest.param({"session": "a\x00b"}, id="session-control"),
    pytest.param({"model": "/models/sample.gguf"}, id="private-model-path"),
    pytest.param({"model": "a\ud800b"}, id="unpaired-surrogate"),
    pytest.param({"agent": "subagent"}, id="codex-agent"),
])
def test_read_and_write_reject_individually_invalid_cells(tmp_path, update):
    # Given one invalid field in an otherwise usable row.
    from aiteam.services.usage_archive import ArchiveError, read_archive, write_archive

    path = tmp_path / "usage"
    row = _codex_row()
    header = write_archive(path, _metadata(), [row])
    original = path.read_bytes()
    invalid = row.model_copy(update=update)

    # When an export tries to replace the file, it fails and leaves the old file intact.
    with pytest.raises(ArchiveError, match="文件不完整"):
        write_archive(path, _metadata(), [invalid])
    assert path.read_bytes() == original

    # When the reader sees that row, checksums and totals alone cannot excuse the defect.
    header.pop("rows_sha256")
    for name in header["totals"]["codex"]:
        if name in update:
            header["totals"]["codex"][name] = update[name]
    path.write_text(
        "\n".join((json.dumps(header), json.dumps(_wire(invalid)))) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ArchiveError, match="文件不完整"):
        read_archive(path)


def test_export_only_serializes_portable_metadata_and_allows_known_zero_amount(tmp_path):
    # Given project metadata arrived with fields outside the archive schema.
    from aiteam.services.usage_archive import read_archive, write_archive

    metadata = _metadata()
    metadata["account"] = "excluded"
    metadata["projects"][0]["root_path"] = "excluded"
    metadata["computer"]["extra"] = "excluded"
    metadata["first_catalog"]["extra"] = "excluded"
    priced_zero = _codex_row().model_copy(update=dict(model="provider/model", amount_pico_usd=0))
    unpriced = _codex_row().model_copy(update=dict(
        model="", amount_pico_usd=None, priced_requests=0, assumed_tier_requests=0,
    ))
    path = tmp_path / "usage"

    # Then only the portable fields reach the gzip payload, and both rows are valid.
    header = write_archive(path, metadata, [priced_zero, unpriced])
    assert read_archive(path).rows == [priced_zero, unpriced]
    assert header["totals"]["codex"]["amount_pico_usd"] == 0
    assert b"excluded" not in gzip.decompress(path.read_bytes())


@pytest.mark.parametrize("damage", [
    "uppercase-computer-id", "computer-email", "project-path", "project-name-control",
    "repeated-project-id", "naive-export-time", "non-utc-catalog-time", "non-utc-claude-catalog-time",
    "negative-pending",
])
def test_read_and_write_validate_header_metadata(tmp_path, damage):
    from aiteam.services.usage_archive import ArchiveError, read_archive, write_archive

    path = tmp_path / "usage"
    metadata = _metadata()
    header = write_archive(path, metadata, [_codex_row()])
    if damage == "uppercase-computer-id":
        header["computer"]["id"] = "A" * 64
    elif damage == "computer-email":
        header["computer"]["name"] = "sample" + "@" + "example.invalid"
    elif damage == "project-path":
        header["projects"][0]["name"] = "/" + "sample/project"
    elif damage == "project-name-control":
        header["projects"][0]["name"] += "\n"
    elif damage == "repeated-project-id":
        header["projects"].append({"id": "project-one", "name": "other"})
    elif damage == "naive-export-time":
        header["exported_at"] = "2026-01-02T03:04:05"
    elif damage == "non-utc-catalog-time":
        header["first_catalog"]["in_use_from"] = "2026-01-01T03:04:05+01:00"
    elif damage == "non-utc-claude-catalog-time":
        header["claude_first_catalog"] = {"version": "claude-example", "in_use_from": "2026-01-01T03:04:05+01:00"}
    elif damage == "negative-pending":
        header["pending_requests"] = -1

    with pytest.raises(ArchiveError, match="文件不完整"):
        write_archive(path, header, [_codex_row()])
    _write_plain(path, header, _codex_row())
    with pytest.raises(ArchiveError, match="文件不完整"):
        read_archive(path)


@pytest.mark.parametrize("dimension", ["compression", "expanded", "line", "rows"])
def test_archive_budget_rejects_file_and_preserves_previous_export(tmp_path, monkeypatch, dimension):
    from aiteam.services import usage_archive, usage_archive_validation

    path = tmp_path / "usage"
    rows = [_codex_row(), _codex_row().model_copy(update=dict(bucket=2700))]
    usage_archive.write_archive(path, _metadata(), rows)
    original = path.read_bytes()
    expanded = gzip.decompress(original)
    if dimension == "compression":
        monkeypatch.setattr(usage_archive, "_MAX_ARCHIVE_BYTES", len(original) - 1, raising=False)
    elif dimension == "expanded":
        monkeypatch.setattr(usage_archive, "_MAX_ARCHIVE_BYTES", len(expanded) - 1, raising=False)
    elif dimension == "line":
        max_line = max(map(len, expanded.splitlines(keepends=True)))
        monkeypatch.setattr(usage_archive, "_MAX_LINE_BYTES", max_line - 1, raising=False)
    elif dimension == "rows":
        monkeypatch.setattr(usage_archive_validation, "_MAX_ROWS", 1, raising=False)

    with pytest.raises(usage_archive.ArchiveError, match="文件不完整"):
        usage_archive.read_archive(path)
    with pytest.raises(usage_archive.ArchiveError, match="文件不完整"):
        usage_archive.write_archive(path, _metadata(), rows)
    assert path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]


def test_interrupted_row_iterator_keeps_previous_archive_and_no_staging_files(tmp_path):
    from aiteam.services.usage_archive import read_archive, write_archive

    path = tmp_path / "usage"
    write_archive(path, _metadata(), [_codex_row()])

    def interrupted():
        yield _claude_row()
        raise RuntimeError("interrupted")

    with pytest.raises(RuntimeError, match="interrupted"):
        write_archive(path, _metadata(), interrupted())
    assert read_archive(path).rows == [_codex_row()]
    assert list(tmp_path.iterdir()) == [path]


def test_project_reference_is_a_zero_based_position_with_original_project_ids(tmp_path):
    from aiteam.services.usage_archive import read_archive, write_archive

    metadata = _metadata()
    metadata["projects"] = [{"id": "project-one", "name": "一"}, {"id": "project-two", "name": "二"}]
    path = tmp_path / "usage"
    rows = [_codex_row().model_copy(update=dict(project=0)), _claude_row().model_copy(update=dict(project=1))]

    write_archive(path, metadata, rows)
    archive = read_archive(path)
    assert archive.projects == metadata["projects"]
    assert [row.project for row in archive.rows] == [0, 1]

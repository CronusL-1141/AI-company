"""scripts/refresh_bundled_pricing.py: the bundled price tables re-checked against LiteLLM's table.

Each case copies the two bundled tables into a scratch repository and runs the script on a
small table, the way release prep runs it. The table is rendered from the bundled records
themselves (tests/unit/_litellm_table.py), so "the same prices" keeps meaning that after a
refresh. What was written is read back from disk: as text, where only check dates may differ,
and with the parsers that read the bundle in production.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from aiteam.clock import utc_now
from aiteam.services import claude_pricing, claude_tariff, pricing, pricing_refresh
from aiteam.services.claude_tariff import Tariff

from .._litellm_table import claude_entry, openai_entry, per_token, table_text

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "refresh_bundled_pricing.py"
_spec = importlib.util.spec_from_file_location("refresh_bundled_pricing_under_test", SCRIPT)
refresh = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(refresh)

BUNDLE = ROOT / "src" / "aiteam" / "data"
OPENAI_FILE, CLAUDE_FILE = "openai_pricing.json", "claude_pricing.json"
PARSERS = {OPENAI_FILE: pricing.parse_catalog, CLAUDE_FILE: claude_pricing.parse_catalog}
# Hand-written cut-offs (Ultrafast), an input limit from the model page (922000) and notes.
CUT_OFF_MODEL = "gpt-6.2-sol"
# Listed without its flex tier: a band the table does not list stays as it is.
PARTLY_LISTED = "gpt-5.4-mini"
SKIPPED_MODEL = "gpt-5.5"
# Only the table lists it: a release re-checks the bundle's own models.
NEW_MODEL = "codex-model-x"
CLAUDE_FAST = "claude-opus-5"  # a fast speed, as the table's multiplier
CLAUDE_BANDS = "claude-haiku-5-5"  # two input bands, the upper one without an end
CLAUDE_PERIODS = "claude-sonnet-5-5"  # a current price period and an older one
CHECK_DATE = '"verified_at": '


def _records(catalog, model, *, period=None):
    return [record for record in catalog.records if record.model == model
            and (period is None or record.effective_from == period)]


def confirming_table() -> dict:
    """A table listing the bundled rates as they are, with other limits and sources than the bundle's."""
    openai = pricing.bundled_catalog()
    claude = claude_pricing.bundled_catalog()
    latest = max(record.effective_from for record in _records(claude, CLAUDE_PERIODS) if record.effective_from)
    partly = [record for record in _records(openai, PARTLY_LISTED) if record.tier != "flex"]
    return {
        CUT_OFF_MODEL: openai_entry(_records(openai, CUT_OFF_MODEL), max_input_tokens=1_050_000,
                                    source="https://developers.openai.com/api/docs/models/gpt-6.2-sol"),
        PARTLY_LISTED: openai_entry(partly, max_input_tokens=128_000),
        # A long-context threshold the catalog cannot take: the model is left out, its bundled rates stay.
        SKIPPED_MODEL: {**openai_entry(_records(openai, PARTLY_LISTED), max_input_tokens=400_000),
                        "input_cost_per_token_above_128k_tokens": Decimal("1.6e-06")},
        NEW_MODEL: openai_entry(_records(openai, PARTLY_LISTED), max_input_tokens=272_000),
        CLAUDE_FAST: claude_entry(_records(claude, CLAUDE_FAST), max_input_tokens=1_000_000),
        CLAUDE_BANDS: claude_entry(_records(claude, CLAUDE_BANDS), max_input_tokens=1_000_000),
        CLAUDE_PERIODS: claude_entry(_records(claude, CLAUDE_PERIODS, period=latest), max_input_tokens=1_000_000),
        "claude-model-x": claude_entry(_records(claude, CLAUDE_FAST), max_input_tokens=1_000_000),
    }


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    data = tmp_path / "repo" / "src" / "aiteam" / "data"
    data.mkdir(parents=True)
    for name in PARSERS:
        shutil.copyfile(BUNDLE / name, data / name)
    return tmp_path / "repo"


@pytest.fixture
def shipped(repo: Path, monkeypatch):
    """The package reads its bundled tables from ``repo``, as a release ships them; call it once the script
    has written them, to drop what was read before."""
    for module in (pricing, claude_tariff):
        monkeypatch.setattr(module, "files", lambda package: repo / "src" / "aiteam")
    yield _forget_the_bundle
    _forget_the_bundle()


def _forget_the_bundle() -> None:
    claude_tariff._bundled_data.cache_clear()
    claude_tariff._first_period.cache_clear()


def _file(repo: Path, name: str) -> Path:
    return repo / "src" / "aiteam" / "data" / name


def _read(repo: Path, name: str):
    return PARSERS[name](_file(repo, name).read_bytes())


def _bytes(repo: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(_file(repo, OPENAI_FILE).parent.iterdir())}


def _table(repo: Path, table: object | None = None) -> str:
    path = repo.parent / "table.json"
    path.write_text(table_text(confirming_table() if table is None else table), encoding="utf-8")
    return str(path)


def _run(repo: Path, *args: str) -> tuple[int, dict]:
    out = repo.parent / "report.json"
    code = refresh.main([*args, "--root", str(repo), "--json", str(out)])
    return code, json.loads(out.read_text(encoding="utf-8"))


def _later_than_every_verification(repo: Path) -> datetime:
    """A moment more than 30 days after every rate of both copied tables was verified."""
    newest = max(record.verified_at for name in PARSERS for record in _read(repo, name).records)
    return newest + timedelta(days=31)


def _changed_lines(before: bytes, after: bytes) -> list[tuple[str, str]]:
    """The lines that differ, pairwise: the serialization is shared and stable, so a value change
    rewrites its own line and nothing else."""
    old, new = before.decode().splitlines(), after.decode().splitlines()
    assert len(old) == len(new)
    return [(was, now) for was, now in zip(old, new) if was != now]


def _raw(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _stale_keys(section: dict) -> set[tuple]:
    return {(entry["model"], entry["tier_or_speed"], entry["min_input_tokens"], entry["max_input_tokens"],
             datetime.fromisoformat(entry["verified_at"])) for entry in section["stale"]}


def test_a_table_that_confirms_the_bundle_moves_only_check_dates(repo):
    """Release day when nothing changed: what a person wrote (limits, cut-offs, sources, notes, the very
    digits of a rate) stays byte for byte, the OpenAI table keeps its version and only the check dates of
    the bands the table lists move; the Claude table, its start of use included, is not touched."""
    before = _bytes(repo)
    openai_before = _read(repo, OPENAI_FILE)
    now = _later_than_every_verification(repo)

    code, report = _run(repo, "--table", _table(repo), "--now", now.isoformat())

    assert code == 0
    after = _bytes(repo)
    assert after[CLAUDE_FILE] == before[CLAUDE_FILE]
    changed = _changed_lines(before[OPENAI_FILE], after[OPENAI_FILE])
    assert changed and all(was.lstrip().startswith(CHECK_DATE) and now_.lstrip().startswith(CHECK_DATE)
                           for was, now_ in changed)
    openai = _read(repo, OPENAI_FILE)
    assert openai.version == openai_before.version and openai.verified_at == now
    assert pricing.checked_again(openai, openai_before)
    rechecked = {(record.model, record.tier) for record in openai.records if record.verified_at == now}
    assert rechecked == {(record.model, record.tier) for record in openai_before.records
                         if record.model == CUT_OFF_MODEL or (record.model == PARTLY_LISTED
                                                             and record.tier != "flex")}
    # A rate a person verified and the table confirms stays the person's, checked now.
    assert ([pricing.rate_verification(record) for record in openai.records]
            == [pricing.rate_verification(record) for record in openai_before.records])
    assert NEW_MODEL not in {record.model for record in openai.records}
    assert report["openai"] | {"stale": None} == {
        "outcome": "unchanged", "version": openai_before.version, "repriced": [],
        "rechecked": [PARTLY_LISTED, CUT_OFF_MODEL], "skipped": {SKIPPED_MODEL: "other_threshold"},
        "stale": None, "error": None}
    assert (report["claude"]["outcome"], report["claude"]["repriced"], report["claude"]["rechecked"]) == (
        "unchanged", [], [])


def test_a_changed_openai_price_changes_that_band_only(repo):
    """One band repriced: its rates are the table's and marked fetched, the band's own notes after the mark;
    its limits, cut-off and source stay as written, and every other band keeps its every byte."""
    path = _file(repo, OPENAI_FILE)
    raw_before = _raw(path)
    table = confirming_table()
    table[CUT_OFF_MODEL]["output_cost_per_token_ultrafast"] = per_token(Decimal("36"))  # 30 per million
    now = _later_than_every_verification(repo)

    code, report = _run(repo, "--table", _table(repo, table), "--now", now.isoformat())

    assert code == 0 and report["openai"]["outcome"] == "updated"
    assert report["openai"]["repriced"] == [CUT_OFF_MODEL]
    raw_after = _raw(path)
    assert raw_after["version"].startswith(f"litellm-{now.date().isoformat()}-")
    assert {key: value for key, value in raw_after.items() if key not in ("version", "verified_at", "records")} == {
        key: value for key, value in raw_before.items() if key not in ("version", "verified_at", "records")}
    repriced = [index for index, (was, now_) in enumerate(zip(raw_before["records"], raw_after["records"]))
                if was["rates"] != now_["rates"]]
    assert [(raw_before["records"][index]["model"], raw_before["records"][index]["tier"],
             raw_before["records"][index]["min_input_tokens"]) for index in repriced] == [
        (CUT_OFF_MODEL, "ultrafast", 0)]
    (index,) = repriced
    was, band = raw_before["records"][index], raw_after["records"][index]
    assert was["effective_until"] is not None  # the fixture's precondition: a hand-written cut-off
    assert {name: Decimal(rate) for name, rate in band["rates"].items()} == {
        **{name: Decimal(rate) for name, rate in was["rates"].items()}, "output": Decimal(36)}
    assert band["notes"] == f"{pricing.REPRICED_MARK} {was['notes']}"
    assert {**band, "rates": was["rates"], "notes": was["notes"]} == {**was, "verified_at": band["verified_at"]}
    for position, (old, new) in enumerate(zip(raw_before["records"], raw_after["records"])):
        if position != index:
            assert {**new, "verified_at": old["verified_at"]} == old


def test_a_changed_claude_price_starts_a_new_price_list_and_keeps_the_rest(repo):
    """Claude's start of use moves with its prices only. The repriced bands keep their limit and source; every
    other band keeps its limit, source and period."""
    path = _file(repo, CLAUDE_FILE)
    raw_before = _raw(path)
    table = confirming_table()
    table[CLAUDE_FAST]["output_cost_per_token"] = per_token(Decimal("30"))  # 25 per million; fast doubles it
    now = _later_than_every_verification(repo)

    code, report = _run(repo, "--table", _table(repo, table), "--now", now.isoformat())

    assert code == 0
    assert (report["claude"]["outcome"], report["claude"]["repriced"]) == ("updated", [CLAUDE_FAST])
    raw_after = _raw(path)
    assert raw_after["version"].startswith(f"litellm-{now.date().isoformat()}-")
    assert datetime.fromisoformat(raw_after["in_use_from"]) == now
    assert raw_after["unpriced_models"] == raw_before["unpriced_models"]
    assert len(raw_after["records"]) == len(raw_before["records"])
    # The table lists each model's current period; Sonnet 5.5's older period is a group it never lists.
    current = max(was["effective_from"] for was in raw_before["records"]
                  if was["model"] == CLAUDE_PERIODS and was["effective_from"])
    confirmed = {(CLAUDE_BANDS, None), (CLAUDE_PERIODS, current)}
    for was, band in zip(raw_before["records"], raw_after["records"]):
        if was["model"] == CLAUDE_FAST:
            assert Decimal(band["rates"]["output"]) == {"standard": 30, "fast": 60}[was["speed"]]
            assert {**band, "rates": was["rates"]} == {**was, "verified_at": band["verified_at"]}
        elif (was["model"], was["effective_from"]) in confirmed:
            assert band == {**was, "verified_at": band["verified_at"]}  # limits (None) and sources as written
            assert datetime.fromisoformat(band["verified_at"]) == now
        else:
            assert band == was
    # The runtime tariff reads the same bytes: a million output tokens at the new 30 USD per million.
    charge = Tariff(json.loads(path.read_bytes())).quote(
        None, CLAUDE_FAST, None, (0, 1_000_000, 0, 0), "standard", None, None)
    assert charge.amount_pico_usd == 30 * 10**12


def test_a_repriced_band_keeps_what_a_person_wrote_on_every_later_check(repo):
    """Re-check of release prep (task e48174ca): after a price change, the next check of the same table took
    the repriced bands for ones nobody wrote. GPT-6.2 Sol took the table's limits and lost its Ultrafast
    cut-off, and Claude Opus 5 took the table's limit and started another price list. Checked twice more,
    the OpenAI table keeps its version and moves only check dates, and the Claude table is not touched."""
    bundled = {name: _raw(_file(repo, name)) for name in PARSERS}
    table = confirming_table()  # limits the bundle does not write: 1050000 for 922000, 1000000 for none
    table[CUT_OFF_MODEL]["output_cost_per_token_ultrafast"] = per_token(Decimal("36"))
    table[CLAUDE_FAST]["output_cost_per_token"] = per_token(Decimal("30"))
    path, first = _table(repo, table), _later_than_every_verification(repo)
    _, report = _run(repo, "--table", path, "--now", first.isoformat())
    assert (report["openai"]["repriced"], report["claude"]["repriced"]) == ([CUT_OFF_MODEL], [CLAUDE_FAST])
    repriced = _bytes(repo)

    for later in (first + timedelta(days=1), first + timedelta(days=2)):
        before = _bytes(repo)
        code, report = _run(repo, "--table", path, "--now", later.isoformat())

        assert code == 0 and (report["openai"]["outcome"], report["claude"]["outcome"]) == ("unchanged", "unchanged")
        after = _bytes(repo)
        assert after[CLAUDE_FILE] == repriced[CLAUDE_FILE]
        changed = _changed_lines(before[OPENAI_FILE], after[OPENAI_FILE])
        assert changed and all(was.lstrip().startswith(CHECK_DATE) for was, _ in changed)
    for name, model in ((OPENAI_FILE, CUT_OFF_MODEL), (CLAUDE_FILE, CLAUDE_FAST)):
        now = {_band_of(band): band for band in _raw(_file(repo, name))["records"]}
        for was in bundled[name]["records"]:
            if was["model"] == model:  # what a person wrote, byte for byte; the notes after the mark
                band = now[_band_of(was)]
                kept = {key: value for key, value in was.items() if key not in ("rates", "verified_at", "notes")}
                assert {key: band[key] for key in kept} == kept
                mark = f"{pricing.REPRICED_MARK} " if band["rates"] != was["rates"] else ""
                assert band.get("notes") == (mark + was["notes"] if name == OPENAI_FILE else None)


def test_the_automatic_check_keeps_what_a_person_wrote_on_bands_a_release_repriced(repo, shipped, tmp_path,
                                                                                    monkeypatch):
    """The same re-check, at runtime: every automatic check lays the table over the bundled tables, so once a
    release shipped repriced bands, each check gave them the table's limits, dropped the cut-off and started
    another Claude price list. Checked twice, both providers find nothing new: the local OpenAI catalog is the
    bundle's but for check dates, and no Claude price list is published."""
    table = {model: entry for model, entry in confirming_table().items() if not model.endswith("-model-x")}
    table[CUT_OFF_MODEL]["output_cost_per_token_ultrafast"] = per_token(Decimal("36"))
    table[CLAUDE_FAST]["output_cost_per_token"] = per_token(Decimal("30"))
    path = Path(_table(repo, table))
    _run(repo, "--table", str(path), "--now", (utc_now() - timedelta(days=2)).isoformat())
    shipped()
    (tmp_path / "data").mkdir()
    monkeypatch.setenv("AITEAM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("AITEAM_PRICING_CATALOG", raising=False)
    bundled, claude = pricing.bundled_catalog(), claude_pricing.bundled_catalog()
    assert "fetched" in {pricing.rate_verification(record) for record in bundled.records}  # repriced, shipped

    for _ in range(2):
        replies = pricing_refresh.refresh_catalog("https://example.invalid/t", download=lambda url: path.read_bytes())
        assert [replies[name]["diagnostics"]["outcome"] for name in ("codex", "claude")] == ["unchanged", "unchanged"]

    local = pricing.load_catalog()
    assert local.version == bundled.version
    assert ([record.model_dump(exclude={"verified_at"}) for record in local.records]
            == [record.model_dump(exclude={"verified_at"}) for record in bundled.records])
    assert not list(claude_tariff.catalog_directory().glob("*.json"))
    assert claude_tariff.history().latest == claude.model_dump(mode="json")


def _band_of(record: dict) -> tuple:
    return (record["model"], record.get("tier", record.get("speed")), record["min_input_tokens"],
            record.get("effective_from"))


def test_the_report_lists_every_rate_the_table_left_unverified_for_30_days(repo):
    openai_before, claude_before = _read(repo, OPENAI_FILE), _read(repo, CLAUDE_FILE)
    now = _later_than_every_verification(repo)

    _, report = _run(repo, "--table", _table(repo), "--now", now.isoformat())

    openai = _read(repo, OPENAI_FILE)
    rechecked = {(record.model, record.tier, record.min_input_tokens) for record in openai.records
                 if record.verified_at == now}
    assert _stale_keys(report["openai"]) == {
        (record.model, record.tier, record.min_input_tokens, record.max_input_tokens, record.verified_at)
        for record in openai_before.records if (record.model, record.tier, record.min_input_tokens) not in rechecked}
    # The same Claude prices publish nothing, so no Claude check date moves.
    assert _stale_keys(report["claude"]) == {
        (record.model, record.speed, record.min_input_tokens, record.max_input_tokens, record.verified_at)
        for record in claude_before.records}


@pytest.mark.parametrize("name, tier_of", [(OPENAI_FILE, "tier"), (CLAUDE_FILE, "speed")], ids=["openai", "claude"])
def test_stale_only_lists_rates_from_their_30th_day_and_neither_fetches_nor_writes(repo, monkeypatch, name, tier_of):
    def no_download(url):
        raise AssertionError("--stale-only fetched the table")

    monkeypatch.setattr(refresh, "_download", no_download)
    catalog, before = _read(repo, name), _bytes(repo)
    oldest = min(record.verified_at for record in catalog.records)
    section = "openai" if name == OPENAI_FILE else "claude"

    code, day_30 = _run(repo, "--stale-only", "--now", (oldest + timedelta(days=30)).isoformat())
    _, day_29 = _run(repo, "--stale-only", "--now", (oldest + timedelta(days=30, microseconds=-1)).isoformat())

    assert code == 0
    assert _bytes(repo) == before
    assert day_30[section]["outcome"] == "not_fetched"
    assert _stale_keys(day_30[section]) == {
        (record.model, getattr(record, tier_of), record.min_input_tokens, record.max_input_tokens, oldest)
        for record in catalog.records if record.verified_at == oldest}
    assert day_29[section]["stale"] == []


def test_a_provider_that_rejects_the_table_keeps_its_file_and_the_other_is_still_written(repo):
    before = _bytes(repo)
    table = confirming_table()
    table[PARTLY_LISTED]["input_cost_per_token"] = per_token(Decimal("75"))  # 100 times the bundle's
    table[CLAUDE_FAST]["output_cost_per_token"] = per_token(Decimal("30"))

    code, report = _run(repo, "--table", _table(repo, table), "--now", _later_than_every_verification(repo).isoformat())

    assert code == 1
    assert _file(repo, OPENAI_FILE).read_bytes() == before[OPENAI_FILE]
    assert _file(repo, CLAUDE_FILE).read_bytes() != before[CLAUDE_FILE]
    assert report["openai"]["outcome"] == "rejected"
    assert (report["openai"]["error"]["code"], report["openai"]["error"]["model"]) == ("rate_jump", PARTLY_LISTED)
    assert report["openai"]["repriced"] == report["openai"]["rechecked"] == []
    assert report["openai"]["stale"]  # of the file as it stands
    assert report["claude"]["outcome"] == "updated"


def _not_json(repo, monkeypatch):
    path = repo.parent / "table.json"
    path.write_text("not json", encoding="utf-8")
    return ["--table", str(path)]


def _unreachable(repo, monkeypatch):
    def get(url, **kwargs):
        raise httpx.ConnectError("no route to host")

    monkeypatch.setattr(refresh.httpx, "get", get)
    return []


@pytest.mark.parametrize("source, outcome, code", [
    (_not_json, "rejected", "structure"),
    (_unreachable, "failed", "download"),
], ids=["not-json", "download-failed"])
def test_a_table_no_provider_can_read_writes_neither_file(repo, monkeypatch, source, outcome, code):
    before = _bytes(repo)

    exit_code, report = _run(repo, *source(repo, monkeypatch), "--now", "2026-12-19T12:00:00Z")

    assert exit_code == 1
    assert _bytes(repo) == before
    assert [section["outcome"] for section in report.values()] == [outcome, outcome]
    assert [section["error"]["code"] for section in report.values()] == [code, code]


def test_an_offset_less_now_is_local_time(repo):
    _run(repo, "--table", _table(repo), "--now", "2027-01-02T03:04:05")

    (record,) = [record for record in _read(repo, OPENAI_FILE).records
                 if (record.model, record.tier) == (PARTLY_LISTED, "standard")]
    assert record.verified_at == datetime(2027, 1, 2, 3, 4, 5).astimezone()


@pytest.mark.parametrize("args", [
    ["--now", "next tuesday"],
    ["--table", "missing-table.json"],
    ["--root", "not-a-repository"],
    ["--stale-only", "--table", "missing-table.json"],
], ids=["bad-now", "missing-table", "bad-root", "stale-only-with-table"])
def test_bad_arguments_exit_2_and_write_nothing(repo, monkeypatch, args):
    monkeypatch.chdir(repo.parent)
    before = _bytes(repo)
    full = ["--root", str(repo), *args] if "--root" not in args else args

    try:
        code = refresh.main(full)
    except SystemExit as exc:  # argparse's own usage errors
        code = exc.code

    assert code == 2
    assert _bytes(repo) == before

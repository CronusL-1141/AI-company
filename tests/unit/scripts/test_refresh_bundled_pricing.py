"""scripts/refresh_bundled_pricing.py: the bundled price tables regenerated from LiteLLM's table.

Each case copies the two bundled tables into a scratch repository and runs the script on a
small table that names models the bundle already has, the way release prep runs it. What
was written is read back from disk with the parsers that read the bundle in production.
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

from aiteam.config.pricing import LITELLM_TABLE_URL
from aiteam.services import claude_pricing, pricing
from aiteam.services.claude_tariff import Tariff
from aiteam.types import PricingClaudeRates, PricingRates

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "refresh_bundled_pricing.py"
_spec = importlib.util.spec_from_file_location("refresh_bundled_pricing_under_test", SCRIPT)
refresh = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(refresh)

BUNDLE = ROOT / "src" / "aiteam" / "data"
OPENAI_FILE, CLAUDE_FILE = "openai_pricing.json", "claude_pricing.json"
PARSERS = {OPENAI_FILE: pricing.parse_catalog, CLAUDE_FILE: claude_pricing.parse_catalog}
OPENAI_MODEL = "gpt-5.4-mini"
SKIPPED_MODEL = "gpt-5.5"
CLAUDE_MODEL = "claude-opus-5"
# LiteLLM lists USD per token; the catalogs hold USD per million tokens.
OPENAI_ENTRY = {
    "litellm_provider": "openai", "mode": "chat", "max_input_tokens": 272000,
    "input_cost_per_token": 8e-07, "cache_read_input_token_cost": 8e-08, "output_cost_per_token": 4.8e-06,
}
TABLE = {
    OPENAI_MODEL: OPENAI_ENTRY,
    # A long-context threshold the catalog cannot take: the model is left out, its bundled rates stay.
    SKIPPED_MODEL: {**OPENAI_ENTRY, "input_cost_per_token_above_128k_tokens": 1.6e-06},
    CLAUDE_MODEL: {
        "litellm_provider": "anthropic", "mode": "chat",
        "input_cost_per_token": 6e-06, "output_cost_per_token": 3e-05, "cache_creation_input_token_cost": 7.5e-06,
        "cache_creation_input_token_cost_above_1hr": 1.2e-05, "cache_read_input_token_cost": 6e-07,
    },
}
OPENAI_RATES = PricingRates(input=Decimal("0.8"), cached_input=Decimal("0.08"), cache_write=Decimal("0.8"),
                            output=Decimal("4.8"))
CLAUDE_RATES = PricingClaudeRates(input=Decimal(6), output=Decimal(30), cache_write_5m=Decimal("7.5"),
                                  cache_write_1h=Decimal(12), cache_read=Decimal("0.6"))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    data = tmp_path / "repo" / "src" / "aiteam" / "data"
    data.mkdir(parents=True)
    for name in PARSERS:
        shutil.copyfile(BUNDLE / name, data / name)
    return tmp_path / "repo"


def _file(repo: Path, name: str) -> Path:
    return repo / "src" / "aiteam" / "data" / name


def _read(repo: Path, name: str):
    return PARSERS[name](_file(repo, name).read_bytes())


def _bytes(repo: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(_file(repo, OPENAI_FILE).parent.iterdir())}


def _table(repo: Path, table: object = TABLE) -> str:
    path = repo.parent / "table.json"
    path.write_text(json.dumps(table), encoding="utf-8")
    return str(path)


def _run(repo: Path, *args: str) -> tuple[int, dict]:
    out = repo.parent / "report.json"
    code = refresh.main([*args, "--root", str(repo), "--json", str(out)])
    return code, json.loads(out.read_text(encoding="utf-8"))


def _later_than_every_verification(repo: Path) -> datetime:
    """A moment more than 30 days after every rate of both copied tables was verified."""
    newest = max(record.verified_at for name in PARSERS for record in _read(repo, name).records)
    return newest + timedelta(days=31)


def _stale_keys(section: dict) -> set[tuple]:
    return {(entry["model"], entry["tier_or_speed"], entry["min_input_tokens"], entry["max_input_tokens"],
             datetime.fromisoformat(entry["verified_at"])) for entry in section["stale"]}


def test_a_listed_model_takes_the_tables_rates_marked_fetched_and_the_rest_stay_as_bundled(repo):
    openai_before, claude_before = _read(repo, OPENAI_FILE), _read(repo, CLAUDE_FILE)
    now = _later_than_every_verification(repo)

    code, report = _run(repo, "--table", _table(repo), "--now", now.isoformat())

    assert code == 0
    openai, claude = _read(repo, OPENAI_FILE), _read(repo, CLAUDE_FILE)
    listed = [record for record in openai.records if record.model == OPENAI_MODEL]
    assert [(record.tier, record.min_input_tokens, record.max_input_tokens, record.rates) for record in listed] == [
        ("standard", 0, 272000, OPENAI_RATES)]
    assert all(pricing.rate_verification(record) == "fetched" and record.verified_at == now for record in listed)
    assert ([record for record in openai.records if record.model != OPENAI_MODEL]
            == [record for record in openai_before.records if record.model != OPENAI_MODEL])
    assert openai.unpriced_models == openai_before.unpriced_models

    def listed_speed(record):
        return (record.model, record.speed) == (CLAUDE_MODEL, "standard")

    assert [(record.source_url, record.rates, record.verified_at) for record in claude.records if listed_speed(record)
            ] == [(LITELLM_TABLE_URL, CLAUDE_RATES, now)]
    assert ([record for record in claude.records if not listed_speed(record)]
            == [record for record in claude_before.records if not listed_speed(record)])
    assert claude.unpriced_models == claude_before.unpriced_models
    # The runtime tariff reads the same bytes: a million input tokens at 6 USD per million.
    charge = Tariff(json.loads(_file(repo, CLAUDE_FILE).read_bytes())).quote(
        None, CLAUDE_MODEL, None, (1_000_000, 0, 0, 0), "standard", None, None)
    assert charge.amount_pico_usd == 6 * 10**12

    assert report["openai"]["outcome"] == report["claude"]["outcome"] == "updated"
    assert (report["openai"]["version"], report["claude"]["version"]) == (openai.version, claude.version)
    assert report["openai"]["refreshed"] == [OPENAI_MODEL]
    assert report["openai"]["skipped"] == {SKIPPED_MODEL: "other_threshold"}
    assert report["claude"]["refreshed"] == [CLAUDE_MODEL]


def test_the_report_lists_every_rate_the_table_left_unverified_for_30_days(repo):
    openai_before, claude_before = _read(repo, OPENAI_FILE), _read(repo, CLAUDE_FILE)
    now = _later_than_every_verification(repo)

    _, report = _run(repo, "--table", _table(repo), "--now", now.isoformat())

    assert _stale_keys(report["openai"]) == {
        (record.model, record.tier, record.min_input_tokens, record.max_input_tokens, record.verified_at)
        for record in openai_before.records if record.model != OPENAI_MODEL}
    assert _stale_keys(report["claude"]) == {
        (record.model, record.speed, record.min_input_tokens, record.max_input_tokens, record.verified_at)
        for record in claude_before.records if (record.model, record.speed) != (CLAUDE_MODEL, "standard")}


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
    jump = {**TABLE, OPENAI_MODEL: {**OPENAI_ENTRY, "input_cost_per_token": 7.5e-05}}  # 100 times the bundle's

    code, report = _run(repo, "--table", _table(repo, jump), "--now", _later_than_every_verification(repo).isoformat())

    assert code == 1
    assert _file(repo, OPENAI_FILE).read_bytes() == before[OPENAI_FILE]
    assert _file(repo, CLAUDE_FILE).read_bytes() != before[CLAUDE_FILE]
    assert report["openai"]["outcome"] == "rejected"
    assert (report["openai"]["error"]["code"], report["openai"]["error"]["model"]) == ("rate_jump", OPENAI_MODEL)
    assert report["openai"]["refreshed"] == []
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


def test_the_same_prices_keep_the_version_and_move_only_the_check_dates_as_the_runtime_check_does(repo):
    table, first = _table(repo), _later_than_every_verification(repo)
    _run(repo, "--table", table, "--now", first.isoformat())
    openai_before, claude_bytes = _read(repo, OPENAI_FILE), _file(repo, CLAUDE_FILE).read_bytes()
    later = first + timedelta(days=1)

    code, report = _run(repo, "--table", table, "--now", later.isoformat())

    assert code == 0
    openai = _read(repo, OPENAI_FILE)
    assert openai.version == openai_before.version == report["openai"]["version"]
    assert pricing.checked_again(openai, openai_before)
    assert openai.verified_at == later
    assert [record.verified_at for record in openai.records] == [
        later if record.model == OPENAI_MODEL else record.verified_at for record in openai_before.records]
    # A Claude check that finds the same prices publishes nothing.
    assert _file(repo, CLAUDE_FILE).read_bytes() == claude_bytes
    assert [(section["outcome"], section["refreshed"]) for section in report.values()] == [
        ("unchanged", [OPENAI_MODEL]), ("unchanged", [])]


def test_an_offset_less_now_is_local_time(repo):
    _run(repo, "--table", _table(repo), "--now", "2027-01-02T03:04:05")

    (record,) = [record for record in _read(repo, OPENAI_FILE).records if record.model == OPENAI_MODEL]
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

"""Re-check the bundled OpenAI and Claude price tables against LiteLLM's public table (release prep).

A person runs this while preparing a release (task e48174ca, decision 09650aef item 5); the
product never schedules it. One table feeds both providers, and each is rebuilt by the
``build_catalog`` the runtime check uses (services/pricing_litellm.py for OpenAI,
services/claude_litellm.py for Claude), with the bundled table itself as both base and
current, and the table narrowed to the models the bundled table prices: a release re-checks
the bundle's own models, and a model only the table lists reaches users through the runtime
check. The merge is the runtime's (``overlay_bands``): a band's rates change only where the
table's differ, and then are marked fetched; what a person wrote about a band (input limits,
effective dates, source, notes) stays; a band the table does not list stays as it is.

Each provider is checked and written on its own: a provider whose build rejects the table
(``CatalogRejected``) keeps its file untouched while the other may still be written; a failed
download or a table that is not a JSON object writes neither. What is written is what the
runtime check publishes (``publication``): the same prices keep the OpenAI table's version and
move only its check dates; the Claude table is left untouched, as a Claude check that finds
the same prices publishes nothing, and its start of use moves only with its prices.

Per provider the report says the outcome (updated / unchanged / rejected / failed, or
not_fetched under --stale-only), the models whose rates this run changed (repriced) and those
whose check date it moved (rechecked, the repriced included), the models the table lists but
the catalog cannot take (with why), and the rates of the file as it stands afterwards whose
verification is 30 days old or more (judged by services.pricing, as for an applied rate).
Stale rates are a reminder only: they never fail the run.

Usage (in the repository):
    python3 scripts/refresh_bundled_pricing.py [--table FILE] [--root DIR] [--now ISO8601] [--json OUT]
    python3 scripts/refresh_bundled_pricing.py --stale-only [--root DIR] [--now ISO8601] [--json OUT]
--table reads a saved copy of the table instead of downloading it; --root is the repository
whose src/aiteam/data/ tables are read and written (default: this checkout); --now stands in
for the current time (an offset-less value is local time).
Exit status: 0 done, stale rates included; 1 the download failed or a provider rejected the
table; 2 bad arguments.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from aiteam.atomic_write import write_text_atomically  # noqa: E402 - after the path is set
from aiteam.clock import utc_now  # noqa: E402
from aiteam.config.pricing import LITELLM_TABLE_URL  # noqa: E402
from aiteam.services import claude_litellm, claude_pricing, pricing, pricing_litellm  # noqa: E402
from aiteam.services.pricing_litellm import CatalogRejected, decode_table  # noqa: E402

DATA_DIR = Path("src", "aiteam", "data")
DOWNLOAD_TIMEOUT_SECONDS = 60


class Provider(NamedTuple):
    """How one bundled table is read, rebuilt and described; records differ by provider."""

    name: str
    file_name: str
    parse: Callable[[bytes], Any]
    build: Callable[..., tuple[Any, dict[str, str]]]
    # What a check writes (None: nothing) and whether the prices changed, given the rebuilt table and the file's.
    publication: Callable[[Any, Any], tuple[Any | None, bool]]
    tier_or_speed: Callable[[Any], str]
    fetched: Callable[[Any], bool]
    # One input band of one price period: what a rate record prices.
    band: Callable[[Any], tuple[Any, ...]]


PROVIDERS = (
    Provider(
        name="openai", file_name="openai_pricing.json", parse=pricing.parse_catalog,
        build=pricing_litellm.build_catalog, publication=pricing.publication,
        tier_or_speed=lambda record: record.tier,
        fetched=lambda record: pricing.rate_verification(record) == "fetched",
        band=lambda record: (record.model, record.tier, record.min_input_tokens),
    ),
    Provider(
        name="claude", file_name="claude_pricing.json", parse=claude_pricing.parse_catalog,
        build=claude_litellm.build_catalog, publication=claude_litellm.publication,
        tier_or_speed=lambda record: record.speed,
        # A Claude rate records no notes; the table's URL as its source is what tells it fetched.
        fetched=lambda record: record.source_url == LITELLM_TABLE_URL,
        band=lambda record: (record.model, record.speed, record.min_input_tokens, record.effective_from),
    ),
)


class ArgumentError(Exception):
    pass


class DownloadError(Exception):
    pass


def _stale_rates(provider: Provider, catalog: Any, now: datetime) -> list[dict[str, Any]]:
    """The catalog's rates whose verification is stale at ``now``, one entry per rate record."""
    stale = []
    for record in catalog.records:
        # One rate at a time: the signal is the production verdict on a rate's age.
        rate = pricing.AppliedRate(record.model, record.model, record.verified_at,
                                   "fetched" if provider.fetched(record) else "manual")
        (signal,) = pricing.price_verification_signals([rate], now=now)
        if signal.status == "stale":
            stale.append({
                "model": record.model, "tier_or_speed": provider.tier_or_speed(record),
                "min_input_tokens": record.min_input_tokens, "max_input_tokens": record.max_input_tokens,
                "verified_at": record.verified_at.astimezone(UTC).isoformat(),
            })
    return sorted(stale, key=lambda entry: (entry["model"], entry["tier_or_speed"], entry["min_input_tokens"]))


def _report(provider: Provider, outcome: str, catalog: Any, now: datetime, *, before: Any = None,
            skipped: Mapping[str, str] | None = None, error: dict[str, Any] | None = None) -> dict[str, Any]:
    """One provider's section; ``catalog`` is its file as it stands after the run, ``before`` as it was
    when this run wrote it (None: the run wrote nothing)."""
    rates = {} if before is None else {provider.band(record): record.rates.model_dump() for record in before.records}
    written = [] if before is None else catalog.records
    return {
        "outcome": outcome, "version": catalog.version,
        "repriced": sorted({record.model for record in written
                            if rates.get(provider.band(record)) != record.rates.model_dump()}),
        "rechecked": sorted({record.model for record in written if record.verified_at == now}),
        "skipped": dict(sorted((skipped or {}).items())), "stale": _stale_rates(provider, catalog, now),
        "error": error,
    }


def _rejection(exc: CatalogRejected) -> dict[str, Any]:
    return {"code": exc.code, "model": exc.model, "detail": exc.detail}


def _as_is(paths: Mapping[str, Path], now: datetime, outcome: str,
           error: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """Each provider's section when no table was read: nothing is written."""
    return {provider.name: _report(provider, outcome, provider.parse(paths[provider.name].read_bytes()), now,
                                   error=error)
            for provider in PROVIDERS}


def _refresh(provider: Provider, table: Mapping[str, Any], path: Path, now: datetime) -> dict[str, Any]:
    """Re-check one bundled table's models against ``table`` and write what the runtime check would publish."""
    current = provider.parse(path.read_bytes())
    own = {record.model for record in current.records}
    try:
        built, skipped = provider.build({model: entry for model, entry in table.items() if model in own},
                                        base=current, current=current, fetched_at=now)
    except CatalogRejected as exc:
        return _report(provider, "rejected", current, now, skipped=exc.skipped_models, error=_rejection(exc))
    written, changed = provider.publication(built, current)
    outcome = "updated" if changed else "unchanged"
    if written is None:
        return _report(provider, outcome, current, now, skipped=skipped)
    write_text_atomically(path, pricing.catalog_text(written))
    return _report(provider, outcome, written, now, before=current, skipped=skipped)


def _download(url: str) -> bytes:
    """The table's bytes. The failure names only the exception's kind and an HTTP status:
    an error message may quote the proxy URL from the environment, credentials included."""
    try:
        response = httpx.get(url, timeout=DOWNLOAD_TIMEOUT_SECONDS, follow_redirects=True)
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise DownloadError(f"HTTP {exc.response.status_code}") from None
    except (httpx.HTTPError, OSError, ValueError) as exc:
        raise DownloadError(type(exc).__name__) from None
    return response.content


def _moment(raw: str | None) -> datetime:
    if raw is None:
        return utc_now()
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ArgumentError(f"--now is not an ISO 8601 time: {raw}") from exc
    return moment.astimezone(UTC)  # an offset-less time is local time


def _paths(root: Path) -> dict[str, Path]:
    paths = {provider.name: root / DATA_DIR / provider.file_name for provider in PROVIDERS}
    missing = [str(path) for path in paths.values() if not path.is_file()]
    if missing:
        raise ArgumentError(f"--root has no bundled price table: {', '.join(missing)}")
    return paths


def _read_table(source: str | None) -> bytes:
    if source is None:
        return _download(LITELLM_TABLE_URL)
    try:
        return Path(source).read_bytes()
    except OSError as exc:
        raise ArgumentError(f"cannot read --table: {type(exc).__name__}") from exc


def run(*, table_source: str | None, root: Path, now: datetime, stale_only: bool) -> dict[str, dict[str, Any]]:
    """Each provider's section of the report (raises ArgumentError)."""
    paths = _paths(root)
    if stale_only:
        return _as_is(paths, now, "not_fetched")
    try:
        table = decode_table(_read_table(table_source))
    except DownloadError as exc:
        return _as_is(paths, now, "failed", {"code": "download", "model": None, "detail": str(exc)})
    except CatalogRejected as exc:  # not JSON, or not an object: no provider can read it
        return _as_is(paths, now, "rejected", _rejection(exc))
    return {provider.name: _refresh(provider, table, paths[provider.name], now) for provider in PROVIDERS}


def _local_day(stamp: str) -> str:
    return datetime.fromisoformat(stamp).astimezone().strftime("%Y-%m-%d")


def render(report: Mapping[str, Mapping[str, Any]]) -> str:
    lines = []
    for name, section in report.items():
        lines.append(f"{name}: {section['outcome']} ({section['version']})")
        if error := section["error"]:
            named = f" [{error['model']}]" if error["model"] else ""
            lines.append(f"  error: {error['code']}{named} {error['detail']}".rstrip())
        if section["repriced"]:
            lines.append(f"  repriced {len(section['repriced'])} models: {', '.join(section['repriced'])}")
        if section["rechecked"]:
            lines.append(f"  rechecked {len(section['rechecked'])} models: {', '.join(section['rechecked'])}")
        if section["skipped"]:
            skipped = ", ".join(f"{model} ({why})" for model, why in section["skipped"].items())
            lines.append(f"  skipped {len(section['skipped'])} models: {skipped}")
        if section["stale"]:
            lines.append(f"  {len(section['stale'])} rates verified 30 or more days ago (model, tier or speed, "
                         "input band, verified on, local date):")
            for entry in section["stale"]:
                upper = entry["max_input_tokens"] if entry["max_input_tokens"] is not None else ""
                lines.append(f"    {entry['model']}  {entry['tier_or_speed']}  {entry['min_input_tokens']}-{upper}"
                             f"  {_local_day(entry['verified_at'])}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--table", help="a saved copy of LiteLLM's table, instead of downloading it")
    source.add_argument("--stale-only", action="store_true",
                        help="only list stale rates of the bundled tables; fetch and write nothing")
    parser.add_argument("--root", type=Path, default=ROOT, help="the repository whose bundled tables to refresh")
    parser.add_argument("--now", help="the current time, ISO 8601 (an offset-less value is local time)")
    parser.add_argument("--json", type=Path, help="also write the report as JSON to this file")
    args = parser.parse_args(argv)
    try:
        report = run(table_source=args.table, root=args.root, now=_moment(args.now), stale_only=args.stale_only)
    except ArgumentError as exc:
        print(f"refresh_bundled_pricing: {exc}", file=sys.stderr)
        return 2
    print(render(report))
    if args.json is not None:
        args.json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 1 if any(section["outcome"] in ("rejected", "failed") for section in report.values()) else 0


if __name__ == "__main__":
    sys.exit(main())

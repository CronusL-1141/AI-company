"""Codex usage from log to price: two accounts' logs, the pricer's clock and its catalog, set by a test."""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
import pytest_asyncio

from aiteam.services import codex_usage_pricer

from .._codex_plan import load_packaged, two_accounts_in_one_log_directory


@pytest_asyncio.fixture
async def shared(tmp_path):
    async with two_accounts_in_one_log_directory(tmp_path) as state:
        yield state


@pytest.fixture
def clock(shared, monkeypatch):
    """The pricer's clock, standing where a test puts it: it dates the catalogs and ends waits."""
    moving = SimpleNamespace(now=shared.now - timedelta(hours=4))
    monkeypatch.setattr(codex_usage_pricer, "utc_now", lambda: moving.now)
    return moving


@pytest.fixture
def prices(shared, monkeypatch):
    """Puts a catalog in use, as an upgrade or the automatic refresh does: a file with other content."""
    path = shared.tmp / "catalog.json"
    monkeypatch.setenv("AITEAM_PRICING_CATALOG", str(path))

    def use(version: str, *, tiers: tuple[str, ...] = ("standard", "fast"), **input_rates: str) -> None:
        """Standard dollars per million input tokens, by model with ``_`` for ``-``; ``fast`` is twice that.
        Checked by a person just now, whatever the last check of the bundled prices left in its rows."""
        catalog = load_packaged()
        (shape,) = [item for item in catalog["records"] if (item["model"], item["tier"], item["min_input_tokens"]) == (
            "gpt-6-astra", "standard", 0)]
        catalog.update(version=version, unpriced_models=[], aliases={}, speed_modes=[], records=[
            {**shape, "model": model.replace("_", "-"), "tier": tier, "notes": "",
             "verified_at": shared.now.isoformat(), "rates": {**shape["rates"], "input": str(Decimal(rate) * times)}}
            for model, rate in input_rates.items() for tier, times in (("standard", 1), ("fast", 2)) if tier in tiers])
        path.write_text(json.dumps(catalog), encoding="utf-8")

    use.path = path
    return use

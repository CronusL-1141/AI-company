"""Recompute a window's dollars from its recorded requests and compare them with the stored ones.

For a person to run by hand (``aiteam account-usage check``): it prices a whole window
again, which is what the account page and the quota sampling must never do. The
intervals are the ones the page shows, the rules those of codex_usage_charges with the
catalogs recorded as in use. Tiers a launch asked for are taken as stored, as the launch
may be gone by now. Writes nothing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from aiteam.services.codex_usage_charges import charge_responses, counted_once
from aiteam.services.codex_usage_rules import PLAN_PROVIDER, own_response
from aiteam.services.plan_pricing import MAIN_LIMIT
from aiteam.services.plan_window_usage import WindowInterval
from aiteam.storage.account_usage import AccountUsageRepository, window_interval
from aiteam.storage.codex_usage_charges import CodexUsageChargeRepository, StoredCharge
from aiteam.types import PricingCatalogPeriod

_CHUNK = 500


@dataclass
class ChargeCheck:
    """One window checked: what is stored, what it comes to now, and where the two part."""

    interval: WindowInterval
    stored_usd: Decimal = Decimal(0)
    recomputed_usd: Decimal = Decimal(0)
    requests: int = 0
    # (response, stored, recomputed); None where there is no amount.
    differing: list[tuple[str, Decimal | None, Decimal | None]] = field(default_factory=list)
    pending: int = 0  # recorded, still to be priced
    not_entered: int = 0  # recorded by their own session, without a row to hold an amount

    @property
    def agrees(self) -> bool:
        return not (self.differing or self.pending or self.not_entered)


async def check_current_windows(db_url: str, *, now: datetime) -> list[ChargeCheck]:
    """Check every account's open windows of the main bucket, as last sampled."""
    accounts, charges = AccountUsageRepository(db_url), CodexUsageChargeRepository(db_url)
    periods = await charges.catalog_periods()
    checks = []
    for account in await accounts.list_accounts():
        for observation, start in await accounts.counted_windows(account.account_key):
            if observation.resets_at > now and observation.limit_id == MAIN_LIMIT:
                checks.append(await _check(charges, window_interval(observation, start), periods))
    return checks


async def _check(
    charges: CodexUsageChargeRepository, interval: WindowInterval, periods: list[PricingCatalogPeriod],
) -> ChargeCheck:
    stored = await charges.stored_charges(interval)
    check = ChargeCheck(interval, requests=len(stored), pending=sum(item.pending for item in stored))
    for offset in range(0, len(stored), _CHUNK):
        chunk = stored[offset:offset + _CHUNK]
        amounts = await _recomputed(charges, chunk, periods)
        for item in chunk:
            again = amounts.get(item.response_id)
            check.stored_usd += item.amount_usd or 0
            check.recomputed_usd += again or 0
            if not item.pending and item.amount_usd != again:
                check.differing.append((item.response_id, item.amount_usd, again))
    unlisted = await charges.recorded_not_entered(interval)
    check.not_entered = sum(own_response(fact) and fact.provider == PLAN_PROVIDER for _, fact in unlisted)
    return check


async def _recomputed(
    charges: CodexUsageChargeRepository, chunk: list[StoredCharge], periods: list[PricingCatalogPeriod],
) -> dict[str, Decimal | None]:
    if not periods:
        return {}
    requested = {item.response_id: item.requested_tier for item in chunk if item.requested_tier is not None}
    facts = counted_once(await charges.recorded([item.response_id for item in chunk]))
    return {charge.response_id: charge.amount_usd for charge in charge_responses(facts, periods, requested)}

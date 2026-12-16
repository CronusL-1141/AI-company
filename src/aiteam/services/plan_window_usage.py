"""What one account used in one quota window, in API-equivalent dollars, from amounts already stored.

Several accounts can write into one set of session logs, so neither the directory nor
the account that happens to be monitored says whose usage a response is. The log does:
with each response it states the quota window the response was served under, and every
account's window resets at its own moment. A response counts for the one account known
to own that window; one that no account, or more than one, can claim is counted apart
and never assigned (docs/account-usage-monitor-design.md section 7).

What each response costs was settled when it was recorded (codex_usage_charges). Nothing
here performs I/O, and nothing here prices a request.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import NamedTuple

from aiteam.services.pricing import AppliedRate, exact_sum, price_verification_signals
from aiteam.types import (
    PRICING_UNPRICED_MODELS_MAX,
    PricingPlanCatalogUse,
    PricingVerificationSignal,
)

# One window is stated with a reset time that wavers by a few seconds between replies,
# and by about ten around its first request (measured over 48,000 replies).
WINDOW_TOLERANCE = timedelta(seconds=30)

# Metered in a bucket of its own: never part of the main one.
SPARK_MODEL = "gpt-5.3-codex-spark"

_STANDARD_TIERS = ("standard", "default")


class WindowInterval(NamedTuple):
    """The usage asked for: one account's window, counted from ``since`` to ``until``."""

    account_key: str
    limit_id: str
    window_duration_ms: int
    resets_at: datetime
    since: datetime
    until: datetime


class ChargedGroup(NamedTuple):
    """Responses of an interval that agree in everything but their number and amount.

    ``resets_at``: when the window asked about resets, as their logs state it; None when
    they state none of that length. ``pending``: still to be priced. ``catalog``: the one
    they were priced at, with the moment it came into use; None while they are not priced.
    """

    limit_id: str | None
    resets_at: datetime | None
    pending: bool
    status: str
    catalog: tuple[datetime, str, str] | None  # in use from, version, content hash
    rate: AppliedRate
    service_tier: str | None
    tier_basis: str | None
    requests: int
    amount_usd: Decimal


@dataclass(frozen=True)
class WindowUsage:
    """An interval's stored amounts added up, and what is not in them.

    ``priced`` requests cost ``total_usd``; ``assumed`` and ``requested`` count those
    whose served tier the logs do not state. ``unpriced`` ones add nothing, and their
    models are named (sorted, bounded): no catalog so far has a price for them.
    ``pending`` ones are still to be priced: with any of them, the total is not one to
    show. ``unattributed`` counts usage of the same period that no known account, or
    more than one, can claim.
    """

    total_usd: Decimal = Decimal(0)
    priced: int = 0
    assumed: int = 0
    requested: int = 0
    unpriced: int = 0
    unpriced_models: list[str] = field(default_factory=list)
    pending: int = 0
    unattributed: int = 0
    pricing_mode: str | None = None
    catalogs: list[PricingPlanCatalogUse] = field(default_factory=list)
    price_verification: list[PricingVerificationSignal] = field(default_factory=list)


def same_window(left: datetime, right: datetime) -> bool:
    """Whether two reset times name one window."""
    return abs(left - right) <= WINDOW_TOLERANCE


def window_owner(resets_at: datetime, known: Mapping[str, Iterable[datetime]]) -> str | None:
    """The only account with a known window resetting at ``resets_at``; None if there is none, or several."""
    owners = {account for account, resets in known.items() if any(same_window(resets_at, item) for item in resets)}
    return owners.pop() if len(owners) == 1 else None


def belongs(limit_id: str | None, resets_at: datetime | None, interval: WindowInterval,
            known: Mapping[str, Iterable[datetime]]) -> bool | None:
    """Whether a response stating this window is the interval's; None when no one account can claim it."""
    if limit_id is not None and limit_id != interval.limit_id:
        return False  # metered in another bucket
    owner = None if limit_id is None or resets_at is None else window_owner(resets_at, known)
    if owner is None:
        return None
    # Around a reset some responses still state the account's previous window: those are not this one's.
    return owner == interval.account_key and same_window(resets_at, interval.resets_at)


def add_up_window(
    groups: Iterable[ChargedGroup], interval: WindowInterval, known: Mapping[str, Iterable[datetime]],
    *, uncounted: int, now: datetime,
) -> WindowUsage:
    """The interval's usage. ``known``: every account's windows; ``uncounted``: usage seen without a response."""
    mine: list[ChargedGroup] = []
    unattributed = uncounted
    for group in groups:
        whose = belongs(group.limit_id, group.resets_at, interval, known)
        if whose is None:
            unattributed += group.requests
        elif whose and group.rate.canonical_model != SPARK_MODEL:
            mine.append(group)
    priced = [group for group in mine if group.status in ("priced", "provisional")]
    unpriced = [group for group in mine if group.status == "unpriced" and not group.pending]
    catalogs: Counter[tuple[datetime, str, str]] = Counter()
    for group in priced:
        catalogs[group.catalog] += group.requests
    return WindowUsage(
        total_usd=exact_sum([group.amount_usd for group in priced]) if priced else Decimal(0),
        priced=_requests(priced),
        assumed=_requests(group for group in priced if group.tier_basis == "assumed"),
        requested=_requests(group for group in priced if group.tier_basis == "requested"),
        unpriced=_requests(unpriced),
        unpriced_models=sorted({group.rate.model for group in unpriced if group.rate.model})[
            :PRICING_UNPRICED_MODELS_MAX],
        pending=_requests(group for group in mine if group.pending),
        unattributed=unattributed, pricing_mode=_pricing_mode(priced),
        catalogs=[PricingPlanCatalogUse(in_use_from=since, version=version, catalog_sha256=digest, request_count=count)
                  for (since, version, digest), count in sorted(catalogs.items())],
        price_verification=price_verification_signals(
            (group.rate for group in [*priced, *unpriced] if group.rate.model), now=now),
    )


def _requests(groups: Iterable[ChargedGroup]) -> int:
    return sum(group.requests for group in groups)


def _pricing_mode(priced: list[ChargedGroup]) -> str | None:
    if not priced:
        return None
    if any(group.tier_basis == "requested" for group in priced):
        return "launch_requested"
    standard = all(group.service_tier in _STANDARD_TIERS for group in priced)
    return "standard_equivalent" if standard else "logged_tier"

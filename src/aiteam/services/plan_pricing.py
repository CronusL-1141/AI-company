"""What a quota window is worth at API prices: the account's recorded usage over the percentage it took.

Both sides cover the same interval, from where the percentage is known to count from
(``counting_start``) to the latest observation. Usage that is not recorded or not
priced yet would make the amount too low without showing, so no amount is given until
it is (docs/account-usage-monitor-design.md section 7). Nothing here performs I/O.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, localcontext
from typing import Any

from aiteam.services.plan_window_usage import WindowUsage, same_window
from aiteam.services.pricing import _precision
from aiteam.types import (
    CodexUsageCoverage,
    PlanUsageSnapshot,
    PricingPlanAnchor,
    PricingPlanCapacityEstimate,
)

MAIN_LIMIT = "codex"


@dataclass(frozen=True)
class CountingStart:
    """Where an estimate counts from: a moment and the percentage already used then."""

    at: datetime
    used_percent: int
    snapshot_id: str | None = None


def window_start(observation: PlanUsageSnapshot) -> datetime:
    return observation.resets_at - timedelta(milliseconds=observation.window_duration_ms)


def counting_start(
    observation: PlanUsageSnapshot, anchor: PricingPlanAnchor | None, drop: PlanUsageSnapshot | None,
) -> CountingStart:
    """The window's own start, where nothing was used yet, or a later sample to count from.

    Such a sample is the one the user chose, while its window lasts, or ``drop``: the last
    one at which the percentage of this window had fallen. Usage does not go back, so its
    allowance changed there (a plan upgrade) and earlier percentages are on another scale.
    """
    samples = [item for item in (anchor, drop) if item is not None
               and same_window(item.resets_at, observation.resets_at) and item.observed_at <= observation.observed_at]
    if not samples:
        return CountingStart(window_start(observation), 0)
    latest = max(samples, key=lambda item: item.observed_at)
    return CountingStart(latest.observed_at, latest.used_percent, latest.snapshot_id)


def _result(observation: PlanUsageSnapshot, **values: Any) -> PricingPlanCapacityEstimate:
    return PricingPlanCapacityEstimate.model_validate({
        "account_key": observation.account_key, "limit_id": observation.limit_id,
        "window_duration_ms": observation.window_duration_ms, "resets_at": observation.resets_at,
        "observed_at": observation.observed_at, "used_percent": observation.used_percent,
        "end_snapshot_id": observation.snapshot_id, **values,
    })


def settled_by_observation(
    observation: PlanUsageSnapshot, start: CountingStart, now: datetime,
) -> PricingPlanCapacityEstimate | None:
    """The answer when no usage needs to be read for it; None when it does."""
    if now >= observation.resets_at:
        return _result(observation, status="expired", used_percent=None)
    if not window_start(observation) <= observation.observed_at <= now:
        return _result(observation, status="unavailable", used_percent=None)
    if observation.limit_id != MAIN_LIMIT:
        return _result(observation, status="unavailable", reason_code="bucket_activity_unattributed")
    if observation.used_percent <= start.used_percent:
        return _result(observation, status="collecting", **_interval(observation, start))
    return None


def incomplete_usage(
    observation: PlanUsageSnapshot, coverage: CodexUsageCoverage,
) -> PricingPlanCapacityEstimate | None:
    """The answer while the logs have not been read up to the observation; None when they have."""
    if coverage.complete_through is not None and coverage.complete_through >= observation.observed_at:
        return None
    if coverage.sources_found is False:
        return _result(observation, status="unavailable", reason_code="local_usage_unavailable")
    return _result(observation, status="unavailable", reason_code="local_usage_incomplete",
                   pending_file_count=coverage.pending_files, pending_bytes=coverage.pending_bytes)


def unpriced_window(observation: PlanUsageSnapshot) -> PricingPlanCapacityEstimate:
    """The answer when no price catalog could ever be read here."""
    return _result(observation, status="unavailable", reason_code="pricing_unavailable")


def estimate_window(
    observation: PlanUsageSnapshot, start: CountingStart, usage: WindowUsage,
) -> PricingPlanCapacityEstimate:
    """The estimate from the recorded usage since ``start``.

    Requests recorded but not priced yet are usage still missing. Without a single
    priced request there is no amount, not an amount of zero: the percentage was used,
    so the usage is elsewhere or no catalog prices it.
    """
    if usage.pending:
        return _result(observation, status="unavailable", reason_code="local_usage_incomplete",
                       pending_request_count=usage.pending)
    delta_percent = observation.used_percent - start.used_percent
    disclosed = {
        **_interval(observation, start),
        "priced_request_count": usage.priced, "assumed_tier_request_count": usage.assumed,
        "requested_tier_request_count": usage.requested,
        "unpriced_models": usage.unpriced_models, "unpriced_request_count": usage.unpriced,
        "unattributed_request_count": usage.unattributed,
        "pricing_mode": usage.pricing_mode, "price_catalogs": usage.catalogs,
        "price_verification": usage.price_verification,
    }
    if not usage.total_usd:
        return _result(observation, status="unavailable", **disclosed,
                       reason_code="pricing_incomplete" if usage.unpriced else "local_usage_unavailable")
    with localcontext() as context:
        context.prec = _precision([usage.total_usd], extra_digits=16)
        total = usage.total_usd * Decimal(100) / Decimal(delta_percent)
    return _result(
        observation, status="estimated", estimated_total_usd=total, delta_usd=usage.total_usd, **disclosed,
        reason_code="pricing_incomplete" if usage.assumed or usage.requested or usage.unpriced else None,
    )


def _interval(observation: PlanUsageSnapshot, start: CountingStart) -> dict[str, Any]:
    return {"interval_start": start.at, "start_snapshot_id": start.snapshot_id,
            "delta_used_percent": max(0, observation.used_percent - start.used_percent)}

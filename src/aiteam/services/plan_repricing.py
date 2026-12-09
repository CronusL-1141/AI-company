"""Pricing a cycle's never-priced requests at the current catalog, when the estimate is read.

A price sample quotes its requests at the catalog of its capture and is never
rewritten. A request that no sample of the cycle priced (that catalog lacked its
model, tier or input band) has no price of its own time: when the estimate is read
it is quoted at the current catalog and added to the cycle (task 79ba5f70;
docs/account-usage-monitor-design.md section 7). Nothing is stored. Every
computation starts again from the cycle's samples, so a request a later sample
prices simply drops out, and a sample's price is never replaced.

Nothing here performs I/O.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime
from decimal import Decimal

# The sample settlement's own judgements: which requests a cycle counts and how.
from aiteam.services.plan_summary import (
    SPARK_MODEL,
    CycleState,
    counts_in_cycle,
    cycle_pricing,
    order_key,
    tier_assumed,
    tier_requested,
)
from aiteam.services.pricing import catalog_digest, exact_sum, quote_requests, resolve_model
from aiteam.types import (
    PRICING_UNPRICED_MODELS_MAX,
    PricingCatalog,
    PricingPlanRepricing,
    PricingPlanSnapshot,
    PricingQuoteRequest,
    PricingUsageEntry,
)

_QUOTE_CHUNK = 1000


def needs_repricing(cycle: CycleState) -> bool:
    """Whether the cycle's samples left requests unpriced: only then can a catalog add anything."""
    return cycle.unpriced > 0


def never_priced(ordered: Iterable[PricingPlanSnapshot], anchor: tuple[datetime, str]) -> list[PricingUsageEntry]:
    """The cycle's main-bucket requests no sample priced, each at its first unpriced occurrence.

    ``ordered``: the window's samples in ``order_key`` order; the cycle is those after
    ``anchor`` (its anchor sample's ``order_key``), counting requests that occurred
    after the anchor's observation, as the sample settlement does.
    """
    anchor_at = anchor[0]
    priced: set[str] = set()
    first_unpriced: dict[str, PricingUsageEntry] = {}
    for snapshot in ordered:
        if order_key(snapshot) <= anchor or snapshot.pricing is None:
            continue
        entries = {entry.request.request_id: entry for entry in snapshot.pricing.entries}
        for quote in snapshot.pricing.quotes:
            for item in quote.items:
                entry = entries[item.request_id]
                if not counts_in_cycle(item, entry, anchor_at):
                    continue
                if item.status == "priced":
                    priced.add(item.request_id)
                else:
                    first_unpriced.setdefault(item.request_id, entry)
    return [entry for request_id, entry in first_unpriced.items() if request_id not in priced]


def reprice_cycle(
    ordered: Iterable[PricingPlanSnapshot], anchor: tuple[datetime, str], catalog: PricingCatalog,
) -> PricingPlanRepricing:
    """Quote the cycle's never-priced requests (``never_priced``) at ``catalog``, as recorded.

    A request ``catalog`` counts as Spark leaves the main bucket: neither priced nor
    unpriced. Linear: each sample item is visited once and each request quoted once.
    """
    gaps = [entry for entry in never_priced(ordered, anchor)
            if resolve_model(entry.request.model, catalog) != SPARK_MODEL]
    amounts: list[Decimal] = []
    assumed = requested = unpriced = 0
    unpriced_models: set[str] = set()
    for offset in range(0, len(gaps), _QUOTE_CHUNK):
        chunk = gaps[offset:offset + _QUOTE_CHUNK]
        quote = quote_requests(PricingQuoteRequest(requests=[entry.request for entry in chunk]), catalog)
        for entry, item in zip(chunk, quote.items, strict=True):
            if item.status == "priced":
                amounts.append(item.amount_usd)
                assumed += tier_assumed(entry)
                requested += tier_requested(entry)
            else:
                unpriced += 1
                unpriced_models.add(entry.request.model)
    return PricingPlanRepricing(
        catalog_version=catalog.version, catalog_sha256=catalog_digest(catalog), total=exact_sum(amounts),
        priced=len(amounts), assumed=assumed, requested=requested, unpriced=unpriced,
        unpriced_models=sorted(unpriced_models)[:PRICING_UNPRICED_MODELS_MAX],
    )


def merge(cycle: CycleState, repricing: PricingPlanRepricing) -> CycleState:
    """The cycle as shown: its samples' settlement plus what ``repricing`` adds.

    The counts add up; the still-unpriced requests are the repricing's (distinct
    requests); the anchor, reason and latest sample's catalog stay the cycle's.
    """
    requested = cycle.requested + repricing.requested
    return replace(
        cycle, total=exact_sum([cycle.total, repricing.total]), pricing=cycle_pricing(cycle.pricing, requested),
        priced=cycle.priced + repricing.priced,
        assumed=cycle.assumed + repricing.assumed, requested=requested,
        unpriced=repricing.unpriced, unpriced_models=tuple(repricing.unpriced_models),
    )

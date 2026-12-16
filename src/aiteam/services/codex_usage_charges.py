"""What one recorded response costs at API prices. Pure rules: nothing here performs I/O.

A response is priced once. It costs what the catalog in use when it was made says,
however late its log is read: a later price change leaves it alone. When that catalog
has no price for it, the first later one that does settles it. Usage from before the
first catalog was noted is priced at that one (docs/account-usage-monitor-design.md
section 7.2).

The tier is the one the log states, else the one its launch requested, else standard.
Launches are registered as late as their run ends (a foreground ``codex exec`` is bound
to its session by what it printed), so where a launch could name another tier the amount
at the standard one is provisional, however old the response: only having looked its
launch up makes it final (codex_usage_pricer).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from itertools import batched

from pydantic import ValidationError

from aiteam.services.codex_local_usage import _FIELDS
from aiteam.services.codex_usage_rules import inherited_copy, ledger_usage, owner_thread
from aiteam.services.pricing import quote_requests, rate_verification
from aiteam.types import (
    CodexLaunchTierEvidence,
    CodexUsageObservation,
    PricingCatalogPeriod,
    PricingQuoteItem,
    PricingQuoteRequest,
    PricingRequestLine,
    PricingUsageCharge,
)

# How long after a response its launch may still be registered. A run is registered when
# it ends, or at the next hook after that; a day outlasts both.
LAUNCH_WAIT = timedelta(hours=24)

ASSUMED_TIER = "standard"
_QUOTED_AT_ONCE = 1000  # the most requests one quote takes


def counted_once(facts: Iterable[tuple[int, CodexUsageObservation]]) -> list[CodexUsageObservation]:
    """One record per response: its own thread's before a fork's copy, then the first recorded."""
    chosen: dict[str, tuple[tuple[bool, int], CodexUsageObservation]] = {}
    for seq, fact in facts:
        if fact.response_id is None:
            continue
        rank = (inherited_copy(fact), seq)
        if fact.response_id not in chosen or rank < chosen[fact.response_id][0]:
            chosen[fact.response_id] = (rank, fact)
    return [fact for _, fact in chosen.values()]


# ---------------------------------------------------------------- service tiers


def launch_candidate(fact: CodexUsageObservation) -> bool:
    """A response of a non-interactive run whose log states no tier at all."""
    return (fact.session_source == "exec" and fact.service_tier is None
            and fact.service_tier_present is False and fact.occurred_at is not None)


def launch_tiers(
    facts: Iterable[CodexUsageObservation], evidence: Iterable[CodexLaunchTierEvidence],
) -> dict[str, str]:
    """Requested tiers, by response, for the identified first turn of one new run.

    ``evidence``: the launches of the storage the facts come from.

    Native presence includes an explicit null, and an unknown context never
    proves absence. A launch receipt supplies no tokens, models or observed tiers.
    """
    by_thread: dict[str, dict[str, CodexLaunchTierEvidence]] = {}
    conflicting: set[str] = set()
    for record in evidence:
        records = by_thread.setdefault(record.thread_id, {})
        previous = records.get(record.launch_id)
        if previous is not None and previous != record:
            conflicting.add(record.thread_id)
        records[record.launch_id] = record
    requested: dict[str, str] = {}
    for fact in facts:
        records = by_thread.get(fact.session_id or "", {})
        if len(records) == 1 and fact.session_id not in conflicting and launch_candidate(fact):
            record = next(iter(records.values()))
            if _launched_by(fact, record):
                requested[fact.response_id] = record.requested_service_tier
    return requested


def _launched_by(fact: CodexUsageObservation, record: CodexLaunchTierEvidence) -> bool:
    if (fact.session_child is not False or fact.parent_thread_id or fact.session_started_at is None
            or fact.thread_id != fact.session_id or fact.turn_id is None):
        return False
    if (fact.session_started_at < record.started_at
            or fact.occurred_at < max(fact.session_started_at, record.started_at)
            or (record.finished_at is not None and fact.occurred_at > record.finished_at)):
        return False
    return fact.turn_id in record.turn_ids if record.turn_ids else fact.turn_id == fact.first_turn_id


# ---------------------------------------------------------------- charges


def charge_responses(
    facts: Sequence[CodexUsageObservation], periods: Sequence[PricingCatalogPeriod], requested: Mapping[str, str],
) -> list[PricingUsageCharge]:
    """Price each response (``counted_once``) at the first of ``periods`` that can, from the one then in use.

    ``periods``: every catalog known, oldest first. ``requested``: the tiers launches asked for.
    """
    charges: list[PricingUsageCharge] = []
    waiting: dict[str, tuple[CodexUsageObservation, PricingRequestLine, int]] = {}
    for fact in facts:
        line = _request_line(fact, requested)
        if line is None:
            charges.append(_unpriced(fact, None, periods[-1], requested))
        else:
            waiting[line.request_id] = (fact, line, _in_use_at(fact.occurred_at, periods))
    last: dict[str, PricingQuoteItem] = {}
    for position, period in enumerate(periods):
        lines = [line for _, line, since in waiting.values() if since <= position]
        for chunk in batched(lines, _QUOTED_AT_ONCE):
            for item in quote_requests(PricingQuoteRequest(requests=list(chunk)), period.catalog).items:
                if item.status == "priced":
                    charges.append(_priced(waiting.pop(item.request_id)[0], item, period, requested))
                else:
                    last[item.request_id] = item
    charges += [_unpriced(fact, last[key], periods[-1], requested) for key, (fact, _, _) in waiting.items()]
    return charges


def _in_use_at(moment: datetime, periods: Sequence[PricingCatalogPeriod]) -> int:
    """The position of the catalog in use at ``moment``; the first one for anything before it."""
    return max((position for position, period in enumerate(periods) if period.in_use_from <= moment), default=0)


def _request_line(fact: CodexUsageObservation, requested: Mapping[str, str]) -> PricingRequestLine | None:
    """What is priced; None when the log states no model or no consistent token counts."""
    usage = ledger_usage(fact.usage)
    if fact.model is None or usage is None:
        return None
    try:
        return PricingRequestLine.model_validate({
            "request_id": fact.response_id, "model": fact.model, "service_tier": _tier(fact, requested)[0],
            **dict(zip(_FIELDS[:4], usage.values[:4], strict=True)),
        })
    except ValidationError:
        return None


def _tier(fact: CodexUsageObservation, requested: Mapping[str, str]) -> tuple[str, str]:
    """The tier a response is priced at, and what says so (``PricingUsageCharge.tier_basis``)."""
    if fact.response_id in requested:
        return requested[fact.response_id], "requested"
    return (fact.service_tier, "logged") if fact.service_tier else (ASSUMED_TIER, "assumed")


def _priced(
    fact: CodexUsageObservation, item: PricingQuoteItem, period: PricingCatalogPeriod,
    requested: Mapping[str, str],
) -> PricingUsageCharge:
    tier, basis = _tier(fact, requested)
    correctable = basis == "assumed" and launch_candidate(fact)
    return PricingUsageCharge(
        response_id=fact.response_id, source_id=owner_thread(fact),
        status="provisional" if correctable else "priced",
        catalog_from=period.in_use_from, model=item.model, canonical_model=item.canonical_model,
        service_tier=tier, tier_basis=basis, amount_usd=item.amount_usd,
        rate_verified_at=item.rate_record.verified_at, rate_verification=rate_verification(item.rate_record),
    )


def _unpriced(
    fact: CodexUsageObservation, item: PricingQuoteItem | None, tried: PricingCatalogPeriod,
    requested: Mapping[str, str],
) -> PricingUsageCharge:
    """``item``: the last catalog's answer; None when the record itself cannot be priced, whatever its model."""
    tier, basis = _tier(fact, requested)
    return PricingUsageCharge(
        response_id=fact.response_id, source_id=owner_thread(fact), status="unpriced", catalog_from=tried.in_use_from,
        model=None if item is None else item.model, canonical_model=None if item is None else item.canonical_model,
        service_tier=tier, tier_basis=basis,
    )

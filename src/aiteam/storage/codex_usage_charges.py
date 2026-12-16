"""What this machine's recorded responses cost (``codex_usage_charges``), and the price catalogs behind it.

Three writers, one direction each:

* the journal enters a response with its fact, and its quota windows when the log
  states them (``enter``, in the transaction that records both);
* the pricer notes each catalog that comes into use (``note_catalog``) and prices what
  is entered (``save``). A ``priced`` row is final: no statement here changes one.

A read only adds up stored amounts (``window_usage``): it never prices a request. What
is still to be priced is one condition (``_pending``), the pricer's and the reads'. The
tables are this machine's own (aiteam.sync.tables); a database that also holds other
nodes' facts counts only the responses whose fact is this node's.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, NamedTuple

from sqlalchemy import (
    ColumnElement,
    Select,
    Text,
    and_,
    bindparam,
    case,
    func,
    literal_column,
    or_,
    select,
    type_coerce,
    update,
)
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from aiteam.clock import parse_utc
from aiteam.services.codex_usage_rules import PLAN_PROVIDER, WINDOW_AT_MOST, charged_response
from aiteam.services.plan_window_usage import ChargedGroup, WindowInterval, WindowUsage, add_up_window, belongs
from aiteam.services.pricing import AppliedRate
from aiteam.storage.codex_usage_facts import counted_here, decoded, id_chunks, ledger_rows, recorded_here
from aiteam.storage.connection import begin_write, get_session
from aiteam.storage.models import (
    AccountPlanSnapshotModel,
    CodexUsageChargeModel,
    CodexUsageObservationModel,
    PricingCatalogPeriodModel,
)
from aiteam.storage.partition import own
from aiteam.storage.pricing_usage_buckets import add_up
from aiteam.types import (
    CodexUsageObservation,
    CodexUsageScanBatch,
    PricingCatalog,
    PricingCatalogPeriod,
    PricingUsageCharge,
)

_Charge, _Fact, _Period = CodexUsageChargeModel, CodexUsageObservationModel, PricingCatalogPeriodModel
_PICO = Decimal(10) ** 12
_REQUESTED_TIER = case((_Charge.tier_basis == "requested", _Charge.service_tier))
# Written out, not bound: SQLite matches a partial index by the text of its condition.
_OPEN = literal_column("codex_usage_charges.status != 'priced'")
_LATEST_CATALOG = select(func.max(_Period.in_use_from)).scalar_subquery()
_COUNT_EVENT = literal_column("codex_usage_observations.kind = 'legacy'")
# What a log states of a response's quota windows.
_STATED = ("limit_id", "primary_window_ms", "primary_resets_at", "secondary_window_ms", "secondary_resets_at")


class OpenCharge(NamedTuple):
    """A response to be priced; ``requested_tier`` once a launch has been found to ask for one."""

    response_id: str
    requested_tier: str | None


class StoredCharge(NamedTuple):
    """One response of an interval as stored, for checking it by hand."""

    response_id: str
    pending: bool
    amount_usd: Decimal | None
    requested_tier: str | None


async def enter(session: AsyncSession, batch: CodexUsageScanBatch) -> None:
    """Enter the responses a scan found, and the windows it states for them, in the journal's transaction.

    What is already entered stays: a copy of a response adds no row, and the first
    windows stated for it stand. One that states windows is entered whoever served it, for
    the plan whose windows they are.
    """
    if batch.windows:
        statement = insert(_Charge)
        await session.execute(statement.on_conflict_do_update(
            index_elements=[_Charge.response_id], set_={name: statement.excluded[name] for name in _STATED},
            where=_Charge.limit_id.is_(None),
        ), [{
            "response_id": item.response_id, "occurred_at": item.occurred_at, "status": "awaiting",
            "limit_id": item.limit_id,
            "primary_window_ms": item.primary.duration_ms if item.primary else None,
            "primary_resets_at": item.primary.resets_at if item.primary else None,
            "secondary_window_ms": item.secondary.duration_ms if item.secondary else None,
            "secondary_resets_at": item.secondary.resets_at if item.secondary else None,
        } for item in batch.windows])
    await enter_responses(session, filter(charged_response, batch.observations))


async def enter_responses(session: AsyncSession, facts: Iterable[CodexUsageObservation]) -> None:
    """Enter the responses of these records, to be priced; one already entered stays as it is."""
    rows = [{"response_id": fact.response_id, "occurred_at": fact.occurred_at, "status": "awaiting"} for fact in facts]
    if rows:
        await session.execute(insert(_Charge).on_conflict_do_nothing(), rows)


class CodexUsageChargeRepository:
    """The charges and catalogs of one database."""

    def __init__(self, db_url: str) -> None:
        self._db_url = db_url

    # ------------------------------------------------------------ catalogs

    async def note_catalog(self, catalog: PricingCatalog, digest: str, origin: str, *, now: datetime) -> None:
        """Record that ``catalog`` is in use from ``now``, unless it already was."""
        async with get_session(self._db_url) as session:
            latest = await _latest_period(session)
        if latest is not None and latest.catalog_sha256 == digest:
            return  # nearly always, and without taking the write lock
        async with get_session(self._db_url) as session:
            await begin_write(session)
            latest = await _latest_period(session)
            if latest is not None:
                if latest.catalog_sha256 == digest:
                    return
                # The order of the moments is the order of use, even if the clock went back.
                now = max(now, latest.in_use_from + timedelta(microseconds=1))
            await session.execute(insert(_Period), [{
                "in_use_from": now, "version": catalog.version, "catalog_sha256": digest, "origin": origin,
                "payload": catalog.model_dump(mode="json"),
            }])

    async def catalog_periods(self, *, after: datetime | None = None) -> list[PricingCatalogPeriod]:
        """The catalogs that came into use after ``after`` (all without it), oldest first."""
        query = select(_Period.in_use_from, type_coerce(_Period.payload, Text)).order_by(_Period.in_use_from)
        if after is not None:
            query = query.where(_Period.in_use_from > after)
        async with get_session(self._db_url) as session:
            rows = (await session.execute(query)).all()
        return [PricingCatalogPeriod(in_use_from=moment, catalog=PricingCatalog.model_validate_json(payload))
                for moment, payload in rows]

    # ------------------------------------------------------------ pricing

    async def to_price(self, latest_catalog: datetime, *, limit: int) -> list[OpenCharge]:
        """Responses still to be priced, ``latest_catalog`` being the last one the caller prices at."""
        query = select(_Charge.response_id, _REQUESTED_TIER).where(_OPEN, _pending(latest_catalog)).limit(limit)
        async with get_session(self._db_url) as session:
            return [OpenCharge(*row) for row in (await session.execute(query)).all()]

    async def counted(self, response_ids: Iterable[str]) -> list[CodexUsageObservation]:
        """The record each of these responses counts by on this node, its usage like its amount."""
        records: list[tuple[int, CodexUsageObservation]] = []
        async with get_session(self._db_url) as session:
            for chunk in id_chunks(response_ids):
                records += (await decoded(session, ledger_rows(_Fact.response_id.in_(chunk))))[0]
            return [fact for _, fact in (await counted_here(session, records)).values()]

    async def sessions_without_tier(self, now: datetime) -> list[str]:
        """The sessions with a response whose launch may still name its tier."""
        query = _without_tier(now).with_only_columns(_Fact.session_id).where(_Fact.session_id.is_not(None)).distinct()
        async with get_session(self._db_url) as session:
            return list(await session.scalars(query))

    async def recorded_without_tier(self, sessions: Collection[str], now: datetime) -> list[CodexUsageObservation]:
        """The records of those responses in ``sessions``."""
        async with get_session(self._db_url) as session:
            records, _ = await decoded(session, _without_tier(now).where(_Fact.session_id.in_(list(sessions))))
            return [fact for _, fact in records]

    async def save(self, charges: Iterable[PricingUsageCharge]) -> None:
        """Store what responses cost; one whose amount is final is left as it is."""
        rows = [_stored(charge) for charge in charges]
        if not rows:
            return
        statement = update(_Charge).where(
            _Charge.response_id == bindparam("charged_id"), _Charge.status != "priced",
        ).values({name: bindparam(name) for name in rows[0] if name != "charged_id"})
        async with get_session(self._db_url) as session:
            await begin_write(session)
            await (await session.connection()).execute(statement, rows)
            await add_up(session, [row["charged_id"] for row in rows])

    async def settle_provisional(self, through: datetime) -> None:
        """Make the provisional amounts of responses made up to ``through`` final."""
        async with get_session(self._db_url) as session:
            await begin_write(session)
            await session.execute(update(_Charge).where(
                _OPEN, _Charge.status == "provisional", _Charge.occurred_at <= through).values(status="priced"))

    # ------------------------------------------------------------ reading

    async def window_usage(self, interval: WindowInterval, *, now: datetime) -> WindowUsage:
        """What the interval's stored amounts come to, and what is not in them."""
        async with get_session(self._db_url) as session:
            return add_up_window(
                await _charged_groups(session, interval), interval, await _account_windows(session, interval),
                uncounted=await _counts_without_responses(session, interval), now=now)

    async def stored_charges(self, interval: WindowInterval) -> list[StoredCharge]:
        """The interval's responses one by one. For checking by hand: an estimate reads only their sums."""
        query = select(
            _Charge.limit_id, _resets_at(interval), _Charge.response_id, _pending(_LATEST_CATALOG),
            _Charge.amount_pico_usd, _REQUESTED_TIER,
        ).where(_within(_Charge.occurred_at, interval), recorded_here(_Charge.response_id)).order_by(
            _Charge.occurred_at)
        async with get_session(self._db_url) as session:
            known = await _account_windows(session, interval)
            rows = (await session.execute(query)).all()
        return [StoredCharge(response_id, pending, None if amount is None else _usd(amount), tier)
                for limit_id, resets_at, response_id, pending, amount, tier in rows
                if belongs(limit_id, resets_at, interval, known)]

    async def recorded_not_entered(self, interval: WindowInterval) -> list[tuple[int, CodexUsageObservation]]:
        """The interval's response records without a row here."""
        entered = select(_Charge.response_id).where(_Charge.response_id == _Fact.response_id)
        async with get_session(self._db_url) as session:
            return (await decoded(session, ledger_rows(
                _within(_Fact.occurred_at, interval), ~entered.correlate(_Fact).exists())))[0]

    async def knows_a_catalog(self) -> bool:
        """Whether any price catalog was ever in use here: without one, nothing can be priced."""
        async with get_session(self._db_url) as session:
            return await session.scalar(select(_Period.in_use_from).limit(1)) is not None


async def _latest_period(session: AsyncSession) -> Any:
    return (await session.execute(
        select(_Period.in_use_from, _Period.catalog_sha256).order_by(_Period.in_use_from.desc()).limit(1),
    )).one_or_none()


def _stored(charge: PricingUsageCharge) -> dict[str, Any]:
    row = charge.model_dump(exclude={"response_id", "amount_usd"})
    amount = None if charge.amount_usd is None else int((charge.amount_usd * _PICO).to_integral_value())
    return {"charged_id": charge.response_id, "amount_pico_usd": amount, **row}


def _without_tier(now: datetime) -> Select:
    """The records of responses at an assumed tier: not final, or without a price in a window maybe still open."""
    # Not as a join: for one, SQLite goes through the whole journal to find the few open responses.
    return ledger_rows(_Fact.response_id.in_(select(_Charge.response_id).where(
        _OPEN, _Charge.tier_basis == "assumed",
        or_(_Charge.status == "provisional", _Charge.occurred_at > now - WINDOW_AT_MOST))))


def _pending(latest_catalog: datetime | ColumnElement[datetime]) -> ColumnElement[bool]:
    """Still to be priced: never tried, or not yet at ``latest_catalog``, which may have the price.

    The only definition of it. The pricer works through these, and while a window has one
    of them no estimate shows an amount; a response the latest catalog has no price for
    either is not one, and is named as unpriced.
    """
    return or_(_Charge.status == "awaiting",
               and_(_Charge.status == "unpriced", _Charge.catalog_from < latest_catalog))


async def pending_count(session: AsyncSession) -> int:
    """How many responses are still to be priced, whenever they were made."""
    return await session.scalar(
        select(func.count()).select_from(_Charge).where(_OPEN, _pending(_LATEST_CATALOG))) or 0


# ---------------------------------------------------------------- one interval


def _within(column: Any, interval: WindowInterval) -> ColumnElement[bool]:
    return and_(column > interval.since, column <= interval.until)


def _resets_at(interval: WindowInterval) -> ColumnElement[datetime | None]:
    """When the response's window of the asked length resets; null when its log states none."""
    return case(
        (_Charge.primary_window_ms == interval.window_duration_ms, _Charge.primary_resets_at),
        (_Charge.secondary_window_ms == interval.window_duration_ms, _Charge.secondary_resets_at),
    )


def _usd(amount: int) -> Decimal:
    return Decimal(amount) / _PICO


async def _charged_groups(session: AsyncSession, interval: WindowInterval) -> list[ChargedGroup]:
    """The interval's stored amounts, added up over everything the estimate tells apart."""
    key = (_Charge.limit_id, _resets_at(interval), _pending(_LATEST_CATALOG), _Charge.status, _Charge.catalog_from,
           _Charge.model, _Charge.canonical_model, _Charge.rate_verified_at, _Charge.rate_verification,
           _Charge.service_tier, _Charge.tier_basis)
    rows = (await session.execute(
        select(*key, func.count(), func.sum(_Charge.amount_pico_usd))
        .where(_within(_Charge.occurred_at, interval), recorded_here(_Charge.response_id)).group_by(*key)
    )).all()
    periods = (await session.execute(select(_Period.in_use_from, _Period.version, _Period.catalog_sha256))).all()
    catalogs = {period.in_use_from: tuple(period) for period in periods}
    return [
        ChargedGroup(limit_id=limit_id, resets_at=resets, pending=pending, status=status,
                     catalog=catalogs.get(catalog_from), rate=AppliedRate(*rate), service_tier=tier,
                     tier_basis=basis, requests=requests, amount_usd=_usd(amount or 0))
        for limit_id, resets, pending, status, catalog_from, *rate, tier, basis, requests, amount in rows
    ]


async def _account_windows(session: AsyncSession, interval: WindowInterval) -> dict[str, list[datetime]]:
    """Reset times every known account reported for windows that can overlap the interval."""
    sample = AccountPlanSnapshotModel

    def stated(name: str) -> ColumnElement:
        return func.json_extract(sample.payload, f"$.{name}")

    rows = (await session.execute(select(sample.account_key, stated("resets_at")).distinct().where(
        sample.observed_at >= interval.since - timedelta(milliseconds=interval.window_duration_ms),
        stated("limit_id") == interval.limit_id, stated("window_duration_ms") == interval.window_duration_ms,
    ))).all()
    windows: dict[str, list[datetime]] = {}
    for account_key, resets_at in rows:
        windows.setdefault(account_key, []).append(parse_utc(resets_at))
    return windows


async def _counts_without_responses(session: AsyncSession, interval: WindowInterval) -> int:
    """Usage events of sessions that never wrote a response record (older Codex versions)."""
    responses = aliased(_Fact)
    silent = select(_Fact.session_id).distinct().where(
        _COUNT_EVENT, _within(_Fact.occurred_at, interval),
        ~select(responses.seq).where(
            responses.session_id == _Fact.session_id, responses.kind == "ledger").correlate(_Fact).exists())
    sessions = (await session.scalars(silent)).all()
    if not sessions:
        return 0
    return int(await session.scalar(select(func.count()).select_from(_Fact).where(
        own(_Fact.origin_node), _Fact.kind == "legacy", _within(_Fact.occurred_at, interval),
        _Fact.session_id.in_(sessions), func.json_extract(_Fact.payload, "$.provider") == PLAN_PROVIDER)) or 0)

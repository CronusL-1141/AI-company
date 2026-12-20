"""Codex sums of settled prices in each 15-minute bucket (``pricing_usage_buckets``).

Claude Code writes to the same ledger via ``claude_usage_amounts`` at measurement time.

A request is priced once, in codex_usage_charges; here its amount is only added up,
under the key its tokens have in usage_time_buckets (docs/usage-overview-design.md
section 4.4). The sums are written in the transaction that changed the charges
(``add_up``), so a reader never sees one without the other, and the same statement over
every bucket gives the same rows: they are a function of the charges alone.

A charge is in the sums once it was tried at a price: from then on it names its model.
A cell without any amount says that none of its requests has a price so far. Only this
node's own responses are added up; the cells of another node arrive by sync.
An imported quarter hour yields when this node has charges to sum for the same session.
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import ColumnElement, Integer, Select, and_, bindparam, case, cast, func, or_, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.base import ReadOnlyColumnCollection

from aiteam.backports import batched
from aiteam.clock import from_timestamp
from aiteam.storage.codex_usage_facts import recorded_here
from aiteam.storage.models import CodexUsageChargeModel, PricingUsageBucketModel, UsageTimeBucketModel
from aiteam.storage.partition import imported, own
from aiteam.storage.usage_displacement import displace_imports
from aiteam.usage_tally import USAGE_BUCKET_SECONDS, bucket_of

_Charge, _Cell, _Usage = CodexUsageChargeModel, PricingUsageBucketModel, UsageTimeBucketModel
_KEY = ("source_id", "bucket_epoch", "model", "service_tier")
# A cell and the usage it is the amount of.
SAME_CELL = and_(*(getattr(_Cell, name) == getattr(_Usage, name) for name in _KEY))
_SUMS = ("amount_pico_usd", "priced_requests", "assumed_tier_requests")
_IDS_AT_ONCE = 400  # ids per IN (...) list


def _charge_epoch() -> ColumnElement[int]:
    # Whole seconds as text: SQLite 3.46 rounds 59.9996 up to the next minute, which may be another bucket.
    second = cast(func.strftime("%s", func.substr(_Charge.occurred_at, 1, 19)), Integer)
    return second - second % USAGE_BUCKET_SECONDS


def _charge_filters(*conditions: ColumnElement[bool]) -> tuple[ColumnElement[bool], ...]:
    return (_Charge.source_id.is_not(None), _Charge.model.is_not(None),
            recorded_here(_Charge.response_id), *conditions)


def _summed(*conditions) -> Select:
    """The cells of the charges meeting ``conditions``."""
    # The usage row has the tier its log states, not one that was assumed or that a launch asked for.
    tier = case((_Charge.tier_basis == "logged", _Charge.service_tier), else_="")
    key = (_Charge.source_id, _charge_epoch(), _Charge.model, tier)
    assumed = case((and_(_Charge.amount_pico_usd.is_not(None), _Charge.tier_basis == "assumed"), 1))
    values = (*key, func.sum(_Charge.amount_pico_usd), func.count(_Charge.amount_pico_usd), func.count(assumed))
    return select(*(value.label(name) for name, value in zip((*_KEY, *_SUMS), values, strict=True))).where(
        *_charge_filters(*conditions),
    ).group_by(*key)


async def add_up(session: AsyncSession, response_ids: Iterable[str]) -> None:
    """Bring the cells of these responses up to their charges, in the transaction that changed the charges."""
    buckets: set[int] = set()
    for chunk in batched(response_ids, _IDS_AT_ONCE):
        buckets.update(bucket_of(moment) for moment in await session.scalars(
            select(_Charge.occurred_at).where(_Charge.response_id.in_(chunk))))
    await write_sums(session, buckets)


async def write_sums(session: AsyncSession, buckets: Iterable[int]) -> None:
    """Make the cells of ``buckets`` (their epoch seconds) what their charges come to; a right one is not written."""
    spans = [{"since": from_timestamp(start), "until": from_timestamp(start + USAGE_BUCKET_SECONDS)}
             for start in sorted(buckets)]
    if not spans:
        return
    span = (_Charge.occurred_at >= bindparam("since"), _Charge.occurred_at < bindparam("until"))
    quarters = select(_Charge.source_id, _charge_epoch()).where(*_charge_filters(*span)).distinct()
    conn = await session.connection()
    await conn.run_sync(displace_imports, quarters, params=spans)
    statement = insert(_Cell).from_select([*_KEY, *_SUMS], _summed(*span))
    new = statement.excluded
    await conn.execute(statement.on_conflict_do_update(
        index_elements=_KEY, set_={name: new[name] for name in _SUMS}, where=_differs(new)), spans)


async def wrong_sums(session: AsyncSession) -> dict[int, int]:
    """How many cells are not what their charges come to, by bucket: none, unless something else wrote them."""
    cells = _summed().subquery()
    same_key = and_(*(getattr(_Cell, name) == cells.c[name] for name in _KEY))
    return dict((await session.execute(
        select(cells.c.bucket_epoch, func.count()).outerjoin(_Cell, same_key)
        .where(or_(_differs(cells.c), imported(_Cell.origin_node)))
        .group_by(cells.c.bucket_epoch).order_by(cells.c.bucket_epoch))).tuples().all())


async def without_usage(session: AsyncSession) -> int:
    """How many of this node's cells have no usage row, or more requests than it: amounts no page can show."""
    return await session.scalar(
        select(func.count()).select_from(_Cell).outerjoin(_Usage, SAME_CELL).where(
            own(_Cell.origin_node), ~imported(_Cell.origin_node),
            or_(_Usage.requests.is_(None), _Cell.priced_requests > _Usage.requests))) or 0


def _differs(summed: ReadOnlyColumnCollection) -> ColumnElement[bool]:
    return or_(*(getattr(_Cell, name).is_distinct_from(summed[name]) for name in _SUMS))

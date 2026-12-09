"""Explicit-database storage for immutable account quota and request evidence."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta
from decimal import Decimal, localcontext

from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from aiteam.clock import utc_now
from aiteam.services.account_usage import validate_batch_window
from aiteam.services.plan_capacity import local_estimate, plan_window_start
from aiteam.services.plan_pricing import estimate_from_cycle, pricing_sample_total, window_status
from aiteam.services.plan_summary import CycleState, PriceWindow, Summary, advance_cycle
from aiteam.services.pricing import _precision, price_verification_signals
from aiteam.storage import plan_repricing_store as repricing_store
from aiteam.storage import plan_summary_store as summary_store
from aiteam.storage.connection import get_session
from aiteam.storage.engine_pool import engine_pool
from aiteam.storage.models import (
    AccountPlanCycleRequestModel,
    AccountPlanPriceAnchorModel,
    AccountPlanPriceSnapshotModel,
    AccountPlanSnapshotModel,
    AccountPlanSummaryModel,
    AccountUsageAccountModel,
    AccountUsageBatchModel,
    AccountUsageRequestModel,
    AccountUsageSnapshotModel,
    Base,
)
from aiteam.storage.partition import elsewhere, own
from aiteam.types import (
    PlanCapacityEstimate,
    PlanCycleKey,
    PlanUsageSnapshot,
    PricingAccount,
    PricingCatalog,
    PricingPlanAnchor,
    PricingPlanAnchorReset,
    PricingPlanCapacityEstimate,
    PricingPlanRepricing,
    PricingPlanSnapshot,
    PricingQuotaSnapshot,
    PricingQuoteItem,
    PricingUsageBatch,
    PricingVerificationSignal,
)

logger = logging.getLogger(__name__)

SummaryUnavailableError = summary_store.SummaryUnavailableError
# A window as read: its latest sample, the key of the cycle shown and that cycle; shown,
# with the answer that only depends on the latest sample at the time it is judged.
_Window = tuple[PricingPlanSnapshot, PlanCycleKey, CycleState]
_Shown = tuple[PricingPlanSnapshot, PricingPlanCapacityEstimate | None, PlanCycleKey, CycleState]


def _judged(windows: list[_Window], at: datetime) -> list[_Shown]:
    return [(latest, window_status(latest, at), cycle_key, cycle) for latest, cycle_key, cycle in windows]
_PAGE_MAX = 500


class AccountUsageRepository:
    """Store account evidence in the explicitly selected SQLite database.

    SQLite's write reservation precedes all validation reads. Independent
    repository instances and processes therefore share the same arbitration,
    including atomic request ownership across differently named batches.
    """

    def __init__(self, db_url: str) -> None:
        if not isinstance(db_url, str) or not db_url.strip():
            raise ValueError("an explicit account usage database URL is required")
        if make_url(db_url).get_backend_name() != "sqlite":
            raise ValueError("account usage storage requires an explicit SQLite database")
        self._db_url = db_url

    @property
    def db_url(self) -> str:
        """The explicitly selected database, for evidence stored beside the account rows."""
        return self._db_url

    async def init_db(self) -> None:
        """Create only this repository's tables, without shared migrations."""
        tables = [
            AccountUsageAccountModel.__table__,
            AccountUsageSnapshotModel.__table__,
            AccountUsageBatchModel.__table__,
            AccountUsageRequestModel.__table__,
            AccountPlanSnapshotModel.__table__,
            AccountPlanPriceSnapshotModel.__table__,
            AccountPlanPriceAnchorModel.__table__,
            AccountPlanSummaryModel.__table__,
            AccountPlanCycleRequestModel.__table__,
        ]
        async with engine_pool.get_engine(self._db_url).begin() as connection:
            await connection.execute(text("BEGIN IMMEDIATE"))
            await connection.run_sync(Base.metadata.create_all, tables=tables)

    @asynccontextmanager
    async def _write_session(self) -> AsyncIterator[AsyncSession]:
        async with get_session(self._db_url) as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            yield session

    @staticmethod
    async def _upsert_account(
        session: AsyncSession, account: PricingAccount,
    ) -> PricingAccount:
        row = await session.get(AccountUsageAccountModel, account.account_key)
        if row is None:
            session.add(AccountUsageAccountModel(
                account_key=account.account_key,
                created_at=account.created_at,
                payload=account.model_dump(mode="json"),
            ))
        else:
            stored = PricingAccount.model_validate(row.payload)
            account = account.model_copy(update={"created_at": stored.created_at})
            row.payload = account.model_dump(mode="json")
        await session.flush()
        return account

    async def upsert_account(self, account: PricingAccount) -> PricingAccount:
        """Update the alias while retaining the original account creation time."""
        account = PricingAccount.model_validate(account.model_dump(mode="python"))
        async with self._write_session() as session:
            return await self._upsert_account(session, account)

    async def get_account(self, account_key: str) -> PricingAccount | None:
        async with get_session(self._db_url) as session:
            row = await session.get(AccountUsageAccountModel, account_key)
            return None if row is None else PricingAccount.model_validate(row.payload)

    async def list_accounts(self) -> list[PricingAccount]:
        async with get_session(self._db_url) as session:
            rows = (await session.scalars(
                select(AccountUsageAccountModel).order_by(
                    AccountUsageAccountModel.created_at,
                    AccountUsageAccountModel.account_key,
                ),
            )).all()
            return [PricingAccount.model_validate(row.payload) for row in rows]

    @staticmethod
    async def _add_snapshot(
        session: AsyncSession, snapshot: PricingQuotaSnapshot,
    ) -> PricingQuotaSnapshot:
        row = await session.get(AccountUsageSnapshotModel, snapshot.snapshot_id)
        if row is not None:
            stored = PricingQuotaSnapshot.model_validate(row.payload)
            if stored != snapshot:
                raise ValueError("snapshot_id already exists with different content")
            return stored
        if await session.get(AccountUsageAccountModel, snapshot.account_key) is None:
            raise ValueError("snapshot account does not exist")
        session.add(AccountUsageSnapshotModel(
            snapshot_id=snapshot.snapshot_id,
            account_key=snapshot.account_key,
            observed_at=snapshot.observed_at,
            payload=snapshot.model_dump(mode="json"),
        ))
        await session.flush()
        return snapshot

    async def add_snapshot(self, snapshot: PricingQuotaSnapshot) -> PricingQuotaSnapshot:
        """Persist an observation once; reject changes to an existing ID."""
        snapshot = PricingQuotaSnapshot.model_validate(snapshot.model_dump(mode="python"))
        async with self._write_session() as session:
            return await self._add_snapshot(session, snapshot)

    async def save_capture(
        self, account: PricingAccount, snapshots: Sequence[PricingQuotaSnapshot],
        *, plan_snapshots: Sequence[PlanUsageSnapshot] = (),
        pricing_plan_snapshots: Sequence[PricingPlanSnapshot] | None = None,
    ) -> tuple[PricingAccount, list[PricingQuotaSnapshot]]:
        """Commit observations atomically without replacing an existing alias."""
        account = PricingAccount.model_validate(account.model_dump(mode="python"))
        validated = [
            PricingQuotaSnapshot.model_validate(snapshot.model_dump(mode="python"))
            for snapshot in snapshots
        ]
        if not validated:
            raise ValueError("a capture must contain at least one snapshot")
        if any(snapshot.account_key != account.account_key for snapshot in validated):
            raise ValueError("captured snapshots must belong to the captured account")
        plans = self._validate_plan_snapshots(account.account_key, validated, plan_snapshots)
        prices = self._validate_pricing_plan_snapshots(account.account_key, validated, pricing_plan_snapshots)
        async with self._write_session() as session:
            row = await session.get(AccountUsageAccountModel, account.account_key)
            stored_account = (
                await self._upsert_account(session, account)
                if row is None else PricingAccount.model_validate(row.payload)
            )
            stored_snapshots = [
                await self._add_snapshot(session, snapshot) for snapshot in validated
            ]
            for plan in plans:
                await self._add_plan_snapshot(session, plan)
            for price in prices:
                await self._add_pricing_plan_snapshot(session, price)
            return stored_account, stored_snapshots

    @staticmethod
    def _validate_pricing_plan_snapshots(
        account_key: str, snapshots: Sequence[PricingQuotaSnapshot],
        pricing_plan_snapshots: Sequence[PricingPlanSnapshot] | None,
    ) -> list[PricingPlanSnapshot]:
        prices = [PricingPlanSnapshot.model_validate(item.model_dump(mode="python"))
                  for item in pricing_plan_snapshots or ()]
        snapshot_ids = {snapshot.snapshot_id for snapshot in snapshots}
        if any(item.account_key != account_key or item.snapshot_id not in snapshot_ids for item in prices):
            raise ValueError("priced plan snapshots must belong to this account capture")
        return prices

    @staticmethod
    async def _add_pricing_plan_snapshot(
        session: AsyncSession, snapshot: PricingPlanSnapshot,
    ) -> PricingPlanSnapshot:
        snapshot = PricingPlanSnapshot.model_validate(snapshot.model_dump(mode="python"))
        row = await session.get(AccountPlanPriceSnapshotModel, snapshot.snapshot_id)
        if row is not None:
            stored = PricingPlanSnapshot.model_validate(row.payload)
            if stored != snapshot:
                raise ValueError("priced plan snapshot_id already exists with different content")
            return stored
        if await session.get(AccountUsageAccountModel, snapshot.account_key) is None:
            raise ValueError("priced plan account does not exist")
        quota = await session.get(AccountUsageSnapshotModel, snapshot.snapshot_id)
        if quota is None:
            raise ValueError("priced plan requires its matching quota snapshot")
        quota = PricingQuotaSnapshot.model_validate(quota.payload)
        if any(getattr(snapshot, field) != getattr(quota, field) for field in (
            "account_key", "limit_id", "window_duration_ms", "resets_at", "observed_at", "used_percent",
        )):
            raise ValueError("priced plan must match the quota account, window and observation")
        pricing = snapshot.pricing
        if pricing is not None:
            interval_usd = pricing_sample_total(pricing)
            if snapshot.activity_usd is not None:
                if pricing.interval_start == snapshot.activity_binding_at:
                    expected_usd = interval_usd
                else:
                    rows = (await session.scalars(select(AccountPlanPriceSnapshotModel).where(
                        AccountPlanPriceSnapshotModel.account_key == snapshot.account_key,
                        AccountPlanPriceSnapshotModel.observed_at == pricing.interval_start,
                    ))).all()
                    previous = [PricingPlanSnapshot.model_validate(row.payload) for row in rows]
                    previous = [item for item in previous if (
                        item.limit_id == snapshot.limit_id and item.window_duration_ms == snapshot.window_duration_ms
                        and item.source == snapshot.source and item.activity_scope == snapshot.activity_scope
                        and item.activity_binding_at == snapshot.activity_binding_at and item.pricing is not None
                        and item.pricing.complete and item.activity_usd is not None
                        and item.pricing.catalog_sha256 == pricing.catalog_sha256
                        and item.pricing.catalog_version == pricing.catalog_version
                        and item.pricing.pricing_mode == pricing.pricing_mode
                    )]
                    if not previous or any(item.activity_usd != previous[0].activity_usd for item in previous):
                        raise ValueError("cumulative dollars require a complete matching previous price observation")
                    with localcontext() as context:
                        context.prec = _precision([previous[0].activity_usd, interval_usd])
                        expected_usd = previous[0].activity_usd + interval_usd
                if snapshot.activity_usd != expected_usd:
                    raise ValueError("cumulative dollars must equal previous dollars plus this priced interval")
        # The cycle state at the window's latest row is kept incrementally
        # (plan_summary_store); one step verifies the stored prediction instead of
        # re-folding the window's whole history on every insert (task 551aee38).
        insert = await summary_store.plan_price_insert(session, snapshot)
        if snapshot.prediction_activity_usd is not None and (
            insert.step is None or snapshot.prediction_activity_usd != insert.step.state.total
        ):
            raise ValueError("prediction cumulative values must equal known prices from the cycle anchor")
        session.add(AccountPlanPriceSnapshotModel(
            id=snapshot.snapshot_id, account_key=snapshot.account_key, observed_at=snapshot.observed_at,
            payload=snapshot.model_dump(mode="json"),
        ))
        await session.flush()
        await summary_store.apply_price_insert(session, insert, snapshot)
        return snapshot

    async def list_plan_price_snapshots(self, account_key: str) -> list[PricingPlanSnapshot]:
        async with get_session(self._db_url) as session:
            rows = (await session.scalars(select(AccountPlanPriceSnapshotModel).where(
                AccountPlanPriceSnapshotModel.account_key == account_key,
            ).order_by(AccountPlanPriceSnapshotModel.observed_at, AccountPlanPriceSnapshotModel.id))).all()
            return [PricingPlanSnapshot.model_validate(row.payload) for row in rows]

    async def list_plan_anchors(self, account_key: str) -> list[PricingPlanAnchor]:
        """Read saved boundaries, including databases predating their table."""
        async with get_session(self._db_url) as session:
            exists = await session.scalar(text(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_plan_price_anchors'",
            ))
            if not exists:
                return []
            rows = (await session.scalars(select(AccountPlanPriceAnchorModel).where(
                AccountPlanPriceAnchorModel.account_key == account_key,
            ).order_by(AccountPlanPriceAnchorModel.limit_id, AccountPlanPriceAnchorModel.window_duration_ms))).all()
            return [PricingPlanAnchor.model_validate(row.payload) for row in rows]

    async def reset_plan_anchor(
        self, account_key: str, request: PricingPlanAnchorReset,
    ) -> PricingPlanAnchor:
        """Reserve the writer before selecting a paired sample and its boundary.

        The paired sample is the window's latest price observation, found through
        the price summary rather than by scanning the account's history.
        """
        request = PricingPlanAnchorReset.model_validate(request.model_dump(mode="python"))
        await self._require_summarised(account_key)
        async with self._write_session() as session:
            now = utc_now()
            price, window, selected = await self._latest_paired_sample(session, account_key, request, now)
            row, previous = await self._anchor_row(
                session, account_key, request.limit_id, request.window_duration_ms)
            if previous is not None and previous.snapshot_id == selected.snapshot_id:
                return previous
            anchor = _anchor_at(selected, previous, now)
            if row is None:
                session.add(AccountPlanPriceAnchorModel(
                    account_key=account_key, limit_id=request.limit_id,
                    window_duration_ms=request.window_duration_ms, payload=anchor.model_dump(mode="json"),
                ))
            else:
                row.payload = anchor.model_dump(mode="json")
            # The anchor is the window's latest observation, so its manual cycle
            # starts right here with nothing counted yet (plan_pricing.fold_window).
            key = (request.limit_id, request.window_duration_ms)
            await summary_store.clear_cycle_requests(session, account_key, key, "manual")
            window.manual = advance_cycle(None, None, selected).state
            window.anchor = (anchor.snapshot_id, anchor.revision)
            await summary_store.save_summary(session, account_key, price)
            await session.flush()
            return anchor

    async def propose_plan_anchor(
        self, account_key: str, request: PricingPlanAnchorReset,
    ) -> PricingPlanAnchor:
        """The anchor a reset sets, chosen from this node's own samples, without writing it.

        On an edge of the multi-host sync: the samples are this node's (partitioned), the
        anchor is shared, so the edge chooses and the center stores (``save_plan_anchor``).
        """
        request = PricingPlanAnchorReset.model_validate(request.model_dump(mode="python"))
        await self._require_summarised(account_key)
        async with get_session(self._db_url) as session:
            now = utc_now()
            _, _, selected = await self._latest_paired_sample(session, account_key, request, now)
            _, previous = await self._anchor_row(
                session, account_key, request.limit_id, request.window_duration_ms)
            if previous is not None and previous.snapshot_id == selected.snapshot_id:
                return previous
            return _anchor_at(selected, previous, now)

    async def save_plan_anchor(self, anchor: PricingPlanAnchor) -> PricingPlanAnchor:
        """Store an anchor chosen where its sample is (``propose_plan_anchor``).

        The sample must be here with the same values (the edge's session face reaches
        the center before its operation runs). The revision is counted here, where
        every node's resets of the window meet; the same sample again changes nothing.
        The node whose sample it is folds its manual cycle from it; another node's fold
        finds no sample of its own under it (aiteam.storage.partition), so its manual
        cycle for the window ends, as an automatic cycle ending would end it.
        """
        anchor = PricingPlanAnchor.model_validate(anchor.model_dump(mode="python"))
        async with self._write_session() as session:
            if await session.get(AccountUsageAccountModel, anchor.account_key) is None:
                raise LookupError("account does not exist")
            sample = await session.get(AccountPlanPriceSnapshotModel, anchor.snapshot_id)
            selected = None if sample is None else PricingPlanSnapshot.model_validate(sample.payload)
            if selected is None or any(getattr(selected, field) != getattr(anchor, field) for field in _ANCHORED):
                raise ValueError("锚点与已保存的价格采样不一致，未重置统计锚点")
            row, previous = await self._anchor_row(
                session, anchor.account_key, anchor.limit_id, anchor.window_duration_ms)
            if previous is not None and previous.snapshot_id == anchor.snapshot_id:
                return previous
            anchor = anchor.model_copy(update={"revision": 1 if previous is None else previous.revision + 1})
            if row is None:
                session.add(AccountPlanPriceAnchorModel(
                    account_key=anchor.account_key, limit_id=anchor.limit_id,
                    window_duration_ms=anchor.window_duration_ms, payload=anchor.model_dump(mode="json")))
            else:
                row.payload = anchor.model_dump(mode="json")
            await session.flush()
            return anchor

    async def _require_summarised(self, account_key: str) -> None:
        if await self.get_account(account_key) is None:
            raise LookupError("account does not exist")
        await summary_store.ensure_summaries(self._db_url, account_key)

    @staticmethod
    async def _latest_paired_sample(
        session: AsyncSession, account_key: str, request: PricingPlanAnchorReset, now: datetime,
    ) -> tuple[Summary, PriceWindow, PricingPlanSnapshot]:
        """The window's latest price sample with its quota twin, in a valid window."""
        if await session.get(AccountUsageAccountModel, account_key) is None:
            raise LookupError("account does not exist")
        price = await summary_store.fresh_summary(session, "price", account_key)
        if price is None:
            raise SummaryUnavailableError("统计摘要正在更新，请稍后重试")
        window = price.windows.get((request.limit_id, request.window_duration_ms))
        selected = None
        if window is not None:
            price_row = await session.get(AccountPlanPriceSnapshotModel, window.last_id)
            quota_row = await session.get(AccountUsageSnapshotModel, window.last_id)
            if price_row is not None and quota_row is not None and quota_row.account_key == account_key:
                selected = PricingPlanSnapshot.model_validate(price_row.payload)
                quota = PricingQuotaSnapshot.model_validate(quota_row.payload)
                if any(getattr(selected, field) != getattr(quota, field) for field in (
                    "account_key", "limit_id", "window_duration_ms", "resets_at", "observed_at", "used_percent",
                )):
                    raise ValueError("最新价格与额度采样不一致，未重置统计锚点")
        if window is None or selected is None:
            raise ValueError("当前窗口尚无已保存的价格与额度采样")
        window_start = selected.resets_at - timedelta(milliseconds=selected.window_duration_ms)
        if not window_start <= selected.observed_at <= now < selected.resets_at:
            raise ValueError("最新采样不在有效额度窗口内，请等待下一次采样")
        return price, window, selected

    @staticmethod
    async def _anchor_row(
        session: AsyncSession, account_key: str, limit_id: str, window_duration_ms: int,
    ) -> tuple[AccountPlanPriceAnchorModel | None, PricingPlanAnchor | None]:
        row = await session.get(AccountPlanPriceAnchorModel, (account_key, limit_id, window_duration_ms))
        return row, None if row is None else PricingPlanAnchor.model_validate(row.payload)

    # ------------------------------------------------------------ bounded reads
    # The monitor round and the account page read only these: each is O(1) in the
    # account's history (task 551aee38). The list_* methods above remain for tools
    # and tests that genuinely need every row.

    async def summaries(self, account_key: str) -> summary_store.AccountSummaries:
        """Current per-window summaries; rebuilt off the event loop when stale."""
        return await summary_store.ensure_summaries(self._db_url, account_key)

    async def latest_plan_snapshot(self, account_key: str) -> PlanUsageSnapshot | None:
        """This node's latest plan observation of the account in (observed_at, snapshot_id) order.

        Where its sampling continues from: another node's observation carries a journal
        position of that node's database (aiteam.storage.partition).
        """
        async with get_session(self._db_url) as session:
            row = await session.scalar(
                select(AccountPlanSnapshotModel).where(AccountPlanSnapshotModel.account_key == account_key,
                                                       own(AccountPlanSnapshotModel.origin_node))
                .order_by(AccountPlanSnapshotModel.observed_at.desc(), AccountPlanSnapshotModel.id.desc())
                .limit(1),
            )
            return None if row is None else PlanUsageSnapshot.model_validate(row.payload)

    async def latest_plan_snapshots_elsewhere(self) -> list[tuple[str, PlanUsageSnapshot]]:
        """Other nodes' latest plan observation per account and window, with their node.

        On the center: what its edges observed, shown as observed (each node folds its
        own quota cycles, aiteam.storage.partition). Empty where every row is this
        node's (standalone, an edge).
        """
        model = AccountPlanSnapshotModel
        position = func.row_number().over(
            partition_by=(model.origin_node, model.account_key, func.json_extract(model.payload, "$.limit_id"),
                          func.json_extract(model.payload, "$.window_duration_ms")),
            order_by=(model.observed_at.desc(), model.id.desc())).label("position")
        latest = select(model.origin_node, model.payload, model.observed_at, position).where(
            elsewhere(model.origin_node)).subquery()
        statement = select(latest.c.origin_node, latest.c.payload).where(latest.c.position == 1).order_by(
            latest.c.origin_node, latest.c.observed_at.desc())
        async with get_session(self._db_url) as session:
            rows = (await session.execute(statement)).all()
        return [(origin, PlanUsageSnapshot.model_validate(payload)) for origin, payload in rows]

    async def get_plan_snapshot(self, snapshot_id: str) -> PlanUsageSnapshot | None:
        async with get_session(self._db_url) as session:
            row = await session.get(AccountPlanSnapshotModel, snapshot_id)
            return None if row is None else PlanUsageSnapshot.model_validate(row.payload)

    async def get_price_snapshot(self, snapshot_id: str) -> PricingPlanSnapshot | None:
        async with get_session(self._db_url) as session:
            row = await session.get(AccountPlanPriceSnapshotModel, snapshot_id)
            return None if row is None else PricingPlanSnapshot.model_validate(row.payload)

    async def price_verification_for_snapshot(
        self, account_key: str, snapshot_id: str, *, now: datetime,
    ) -> list[PricingVerificationSignal] | None:
        """Project only the latest sample's distinct applied-rate evidence.

        SQLite expands and groups the JSON on its driver worker; the event loop
        never decodes or validates the 10,000-entry snapshot a second time. Each
        selected item is one complete, observed quote item, validated normally.
        The caller's existing summary read still validates the complete snapshot.
        """
        async with get_session(self._db_url) as session:
            values = (await session.execute(text("""
                SELECT item.value
                FROM account_plan_price_snapshots AS snapshot
                LEFT JOIN json_each(snapshot.payload, '$.pricing.quotes') AS quote ON 1
                LEFT JOIN json_each(quote.value, '$.items') AS item ON 1
                WHERE snapshot.account_key = :account_key AND snapshot.id = :snapshot_id
                GROUP BY json_extract(item.value, '$.model'),
                         json_extract(item.value, '$.canonical_model'),
                         json_extract(item.value, '$.status'),
                         json_extract(item.value, '$.rate_record')
            """), {"account_key": account_key, "snapshot_id": snapshot_id})).scalars().all()
        if not values:
            return None
        items = [PricingQuoteItem.model_validate_json(value) for value in values if value is not None]
        return price_verification_signals(items, now=now)

    async def preview_prediction(
        self, account_key: str, window: PriceWindow | None, candidate: PricingPlanSnapshot,
    ) -> Decimal:
        """The prediction value ``candidate`` must carry if saved after ``window``'s latest row."""
        key = (candidate.limit_id, candidate.window_duration_ms)
        async with get_session(self._db_url) as session:
            step = await summary_store.cycle_step(
                session, account_key, key, "auto",
                window.auto if window is not None else None,
                window.last_used_percent if window is not None else None, candidate,
            )
        return step.state.total

    async def _first_plan_at_or_after(
        self, account_key: str, key: tuple[str, int], since: datetime,
    ) -> PlanUsageSnapshot | None:
        """The window's first plan observation at or after ``since``, in stored order."""
        cursor: tuple[datetime, str] | None = None
        async with get_session(self._db_url) as session:
            while True:
                query = select(AccountPlanSnapshotModel).where(
                    AccountPlanSnapshotModel.account_key == account_key,
                    AccountPlanSnapshotModel.observed_at >= since,
                )
                if cursor is not None:
                    query = query.where(
                        (AccountPlanSnapshotModel.observed_at > cursor[0])
                        | ((AccountPlanSnapshotModel.observed_at == cursor[0])
                           & (AccountPlanSnapshotModel.id > cursor[1])),
                    )
                rows = (await session.scalars(query.order_by(
                    AccountPlanSnapshotModel.observed_at, AccountPlanSnapshotModel.id,
                ).limit(32))).all()
                if not rows:
                    return None
                for row in rows:
                    snapshot = PlanUsageSnapshot.model_validate(row.payload)
                    if (snapshot.limit_id, snapshot.window_duration_ms) == key:
                        return snapshot
                cursor = rows[-1].observed_at, rows[-1].id

    async def plan_estimates(self, account_key: str, *, now: datetime) -> list[PlanCapacityEstimate]:
        """``estimate_plan_capacity`` over the account's history, from the summary."""
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be a timezone-aware datetime")
        state = await self.summaries(account_key)
        results = []
        for key in sorted(state.plan.windows):
            window = state.plan.windows[key]
            latest = await self.get_plan_snapshot(window.last_id)
            if latest is None:
                raise SummaryUnavailableError("summary names a missing plan snapshot")
            early, window_start = plan_window_start(latest, now)
            if early is not None:
                results.append(early)
                continue
            run_start = (
                await self.get_plan_snapshot(window.run_start_id) if window.run_start_id is not None else None
            )
            if run_start is None:
                raise SummaryUnavailableError("summary names a missing local run start")
            # The in-window run starts at the later of the unbroken run's first
            # sample and the first sample inside the current quota window.
            baseline = run_start if run_start.observed_at >= window_start else (
                await self._first_plan_at_or_after(account_key, key, window_start)
            )
            results.append(local_estimate(latest, baseline))
        return results

    async def pricing_plan_estimates(
        self, account_key: str, *, now: datetime, catalog: PricingCatalog | None = None,
    ) -> list[PricingPlanCapacityEstimate]:
        """``estimate_pricing_plan_capacity`` over the account's history and anchors, from the summary.

        With ``catalog``, the shown cycles' never-priced requests are priced at it
        (plan_repricing_store) from the same samples the summary describes. When the
        child read other samples, the summary is read again and its windows judged at
        the clock read after it, never earlier than this read has judged before: samples
        committed meanwhile were observed before the re-read, and ``now`` would take them
        for samples from the future. Once the summary has been read, nothing the
        repricing meets (a failed child, a summary that cannot be read again, samples
        that keep changing, ``DEADLINE_SECONDS`` passing) costs the estimates read last:
        they stay, at the samples' prices.
        """
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be a timezone-aware datetime")
        deadline = asyncio.get_running_loop().time() + repricing_store.DEADLINE_SECONDS
        fingerprint, windows = await self._read_windows(account_key)
        shown = _judged(windows, now)
        added: dict[PlanCycleKey, PricingPlanRepricing] = {}
        if catalog is not None:
            shown, added = await self._repriced(account_key, fingerprint, shown, catalog, now, deadline)
        return [early if early is not None else estimate_from_cycle(latest, cycle, added.get(cycle_key))
                for latest, early, cycle_key, cycle in shown]

    async def _read_windows(self, account_key: str) -> tuple[tuple[int, str | None], list[_Window]]:
        """The price summary's fingerprint and, per window, its latest sample and the cycle shown."""
        state = await self.summaries(account_key)
        windows = []
        for key in sorted(state.price.windows):
            window = state.price.windows[key]
            latest = await self.get_price_snapshot(window.last_id)
            if latest is None or window.auto is None:
                raise SummaryUnavailableError("summary names a missing price snapshot")
            kind, cycle = ("manual", window.manual) if window.manual is not None else ("auto", window.auto)
            windows.append((latest, (*key, kind), cycle))
        return (state.price.count, state.price.last_id), windows

    async def _repriced(
        self, account_key: str, fingerprint: tuple[int, str | None], shown: list[_Shown], catalog: PricingCatalog,
        now: datetime, deadline: float,
    ) -> tuple[list[_Shown], dict[PlanCycleKey, PricingPlanRepricing]]:
        """What ``catalog`` adds to the shown cycles, and the windows it adds to (read
        again while the child reads other samples; the last ones read when it gives up)."""
        at = now
        try:
            async with asyncio.timeout_at(deadline):
                for attempt in range(repricing_store.ATTEMPTS):
                    if attempt:
                        fingerprint, windows = await self._read_windows(account_key)
                        at = max(at, utc_now())  # after the read: every sample it read was observed before
                        shown = _judged(windows, at)
                    with suppress(repricing_store.RepricingStale):
                        return shown, await repricing_store.reprice_shown_cycles(
                            self._db_url, account_key, fingerprint,
                            {cycle_key: cycle for _, early, cycle_key, cycle in shown if early is None}, catalog,
                        )
            reason = "its samples kept changing while read"
        except TimeoutError:
            reason = f"past its {repricing_store.DEADLINE_SECONDS:.0f}s deadline"
        except (SummaryUnavailableError, OperationalError) as exc:
            reason = f"the summary could not be read again: {exc}"
        logger.warning("Repricing skipped for %s…, estimates keep the samples' prices: %s", account_key[:8], reason)
        return shown, {}

    async def latest_quota_observation(self, account_key: str) -> tuple[datetime, list[datetime]] | None:
        """When the account was last captured, and the window resets that capture reported."""
        async with get_session(self._db_url) as session:
            latest = await session.scalar(
                select(func.max(AccountUsageSnapshotModel.observed_at))
                .where(AccountUsageSnapshotModel.account_key == account_key),
            )
            if latest is None:
                return None
            rows = (await session.scalars(select(AccountUsageSnapshotModel).where(
                AccountUsageSnapshotModel.account_key == account_key,
                AccountUsageSnapshotModel.observed_at == latest,
            ).limit(64))).all()
            resets = [PricingQuotaSnapshot.model_validate(row.payload).resets_at for row in rows]
            return latest, resets

    async def count_snapshots(self, account_key: str) -> int:
        async with get_session(self._db_url) as session:
            return int(await session.scalar(
                select(func.count()).select_from(AccountUsageSnapshotModel)
                .where(AccountUsageSnapshotModel.account_key == account_key),
            ) or 0)

    async def page_snapshots(
        self, account_key: str, *, limit: int = 100, before: tuple[datetime, str] | None = None,
    ) -> tuple[list[PricingQuotaSnapshot], tuple[datetime, str] | None]:
        """Quota observations newest first, with a keyset cursor for the next page."""
        limit = max(1, min(int(limit), _PAGE_MAX))
        model = AccountUsageSnapshotModel
        query = select(model).where(model.account_key == account_key)
        if before is not None:
            query = query.where(
                (model.observed_at < before[0])
                | ((model.observed_at == before[0]) & (model.snapshot_id < before[1])),
            )
        async with get_session(self._db_url) as session:
            rows = (await session.scalars(query.order_by(
                model.observed_at.desc(), model.snapshot_id.desc(),
            ).limit(limit + 1))).all()
        items = [PricingQuotaSnapshot.model_validate(row.payload) for row in rows[:limit]]
        cursor = (rows[limit - 1].observed_at, rows[limit - 1].snapshot_id) if len(rows) > limit else None
        return items, cursor

    @staticmethod
    def _validate_plan_snapshots(
        account_key: str, snapshots: Sequence[PricingQuotaSnapshot],
        plan_snapshots: Sequence[PlanUsageSnapshot],
    ) -> list[PlanUsageSnapshot]:
        """Keep optional plan records inside their actual capture batch."""
        plans = [
            PlanUsageSnapshot.model_validate(snapshot.model_dump(mode="python"))
            for snapshot in plan_snapshots
        ]
        snapshot_ids = {snapshot.snapshot_id for snapshot in snapshots}
        if any(plan.account_key != account_key for plan in plans):
            raise ValueError("plan snapshots must belong to the captured account")
        if any(plan.snapshot_id not in snapshot_ids for plan in plans):
            raise ValueError("plan snapshots must match quota snapshots in the capture")
        return plans

    @staticmethod
    async def _add_plan_snapshot(
        session: AsyncSession, snapshot: PlanUsageSnapshot,
    ) -> PlanUsageSnapshot:
        """Store one immutable plan observation without altering existing quota data."""
        snapshot = PlanUsageSnapshot.model_validate(snapshot.model_dump(mode="python"))
        row = await session.get(AccountPlanSnapshotModel, snapshot.snapshot_id)
        if row is not None:
            stored = PlanUsageSnapshot.model_validate(row.payload)
            if stored != snapshot:
                raise ValueError("plan snapshot_id already exists with different content")
            return stored
        if await session.get(AccountUsageAccountModel, snapshot.account_key) is None:
            raise ValueError("plan snapshot account does not exist")
        quota = await session.get(AccountUsageSnapshotModel, snapshot.snapshot_id)
        if quota is None:
            raise ValueError("plan snapshot requires its corresponding quota snapshot")
        stored_quota = PricingQuotaSnapshot.model_validate(quota.payload)
        if any(getattr(snapshot, name) != getattr(stored_quota, name) for name in (
            "account_key", "limit_id", "window_duration_ms", "resets_at", "observed_at", "used_percent",
        )):
            raise ValueError("plan snapshot must match the quota account, window and observation")
        summary = await summary_store.fresh_summary(session, "plan", snapshot.account_key)
        session.add(AccountPlanSnapshotModel(
            id=snapshot.snapshot_id, account_key=snapshot.account_key,
            observed_at=snapshot.observed_at, payload=snapshot.model_dump(mode="json"),
        ))
        await session.flush()
        await summary_store.apply_plan_insert(session, snapshot, summary)
        return snapshot

    async def add_plan_snapshot(self, snapshot: PlanUsageSnapshot) -> PlanUsageSnapshot:
        """Add an observation for an already-persisted matching quota snapshot."""
        async with self._write_session() as session:
            return await self._add_plan_snapshot(session, snapshot)

    async def list_plan_snapshots(self, account_key: str) -> list[PlanUsageSnapshot]:
        """Read immutable plan observations in stable chronological order."""
        async with get_session(self._db_url) as session:
            rows = (await session.scalars(
                select(AccountPlanSnapshotModel)
                .where(AccountPlanSnapshotModel.account_key == account_key)
                .order_by(AccountPlanSnapshotModel.observed_at, AccountPlanSnapshotModel.id),
            )).all()
            return [PlanUsageSnapshot.model_validate(row.payload) for row in rows]

    async def get_snapshot(self, snapshot_id: str) -> PricingQuotaSnapshot | None:
        async with get_session(self._db_url) as session:
            row = await session.get(AccountUsageSnapshotModel, snapshot_id)
            return None if row is None else PricingQuotaSnapshot.model_validate(row.payload)

    async def list_snapshots(self, account_key: str) -> list[PricingQuotaSnapshot]:
        async with get_session(self._db_url) as session:
            rows = (await session.scalars(
                select(AccountUsageSnapshotModel)
                .where(AccountUsageSnapshotModel.account_key == account_key)
                .order_by(
                    AccountUsageSnapshotModel.observed_at,
                    AccountUsageSnapshotModel.snapshot_id,
                ),
            )).all()
            return [PricingQuotaSnapshot.model_validate(row.payload) for row in rows]

    async def add_batch(self, batch: PricingUsageBatch) -> PricingUsageBatch:
        """Validate a snapshot interval and claim every request in one commit."""
        batch = PricingUsageBatch.model_validate(batch.model_dump(mode="python"))
        async with self._write_session() as session:
            row = await session.get(AccountUsageBatchModel, batch.batch_id)
            if row is not None:
                stored = PricingUsageBatch.model_validate(row.payload)
                if stored != batch:
                    raise ValueError("batch_id already exists with different content")
                return stored
            start = await session.get(AccountUsageSnapshotModel, batch.start_snapshot_id)
            end = await session.get(AccountUsageSnapshotModel, batch.end_snapshot_id)
            if start is None or end is None:
                raise ValueError("both batch snapshots must exist")
            validate_batch_window(
                batch,
                PricingQuotaSnapshot.model_validate(start.payload),
                PricingQuotaSnapshot.model_validate(end.payload),
            )
            request_ids = [entry.request.request_id for entry in batch.entries]
            if len(request_ids) != len(set(request_ids)):
                raise ValueError("request_id must be unique within the batch")
            if request_ids:
                existing = await session.scalar(
                    select(AccountUsageRequestModel.request_id)
                    .where(
                        AccountUsageRequestModel.request_id.in_(request_ids),
                    )
                    .limit(1),
                )
                if existing is not None:
                    raise ValueError("a request_id already belongs to another account batch")
            session.add(AccountUsageBatchModel(
                batch_id=batch.batch_id,
                account_key=batch.account_key,
                created_at=utc_now(),
                payload=batch.model_dump(mode="json"),
            ))
            session.add_all([
                AccountUsageRequestModel(
                    account_key=batch.account_key,
                    request_id=request_id,
                    batch_id=batch.batch_id,
                )
                for request_id in request_ids
            ])
            await session.flush()
            return batch

    async def get_batch(self, batch_id: str) -> PricingUsageBatch | None:
        async with get_session(self._db_url) as session:
            row = await session.get(AccountUsageBatchModel, batch_id)
            return None if row is None else PricingUsageBatch.model_validate(row.payload)

    async def list_batches(self, account_key: str) -> list[PricingUsageBatch]:
        async with get_session(self._db_url) as session:
            rows = (await session.scalars(
                select(AccountUsageBatchModel)
                .where(AccountUsageBatchModel.account_key == account_key)
                .order_by(AccountUsageBatchModel.created_at, AccountUsageBatchModel.batch_id),
            )).all()
            return [PricingUsageBatch.model_validate(row.payload) for row in rows]


def _anchor_at(selected: PricingPlanSnapshot, previous: PricingPlanAnchor | None, now: datetime) -> PricingPlanAnchor:
    """The boundary a reset sets at ``selected``, one revision past ``previous``."""
    return PricingPlanAnchor(
        **{field: getattr(selected, field) for field in _ANCHORED},
        reset_at=now, revision=1 if previous is None else previous.revision + 1,
    )


# What an anchor copies from the sample it is set at.
_ANCHORED = ("account_key", "limit_id", "window_duration_ms", "snapshot_id", "observed_at", "used_percent",
             "resets_at")

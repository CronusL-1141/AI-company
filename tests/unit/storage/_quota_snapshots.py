"""Read one stored quota observation back, by the id its capture gave it."""

from __future__ import annotations

from aiteam.storage.account_usage import AccountUsageRepository
from aiteam.storage.connection import get_session
from aiteam.storage.models import AccountUsageSnapshotModel
from aiteam.types import PricingQuotaSnapshot


async def saved_snapshot(repository: AccountUsageRepository, snapshot_id: str) -> PricingQuotaSnapshot | None:
    async with get_session(repository.db_url) as session:
        row = await session.get(AccountUsageSnapshotModel, snapshot_id)
        return None if row is None else PricingQuotaSnapshot.model_validate(row.payload)

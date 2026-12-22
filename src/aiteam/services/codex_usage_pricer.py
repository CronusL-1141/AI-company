"""Pricing the responses the recorder enters, once each, as they come in.

Runs inside the recorder's tick (codex_usage_recorder), so it has no timer of its own
and never runs for a page read or a quota sample as such. Each run first notes which
price catalog is in use, then prices what is open, a small batch at a time: pure
Python, so the batches go to a worker thread and stay short enough for the event loop
to get its turn. What the run's time does not cover is open for the next one, and no
estimate shows an amount while a response of its window is
(docs/account-usage-monitor-design.md section 7.2).
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

from aiteam.clock import utc_now
from aiteam.services import codex_exec_launch
from aiteam.services.codex_usage_charges import LAUNCH_WAIT, charge_responses, launch_tiers
from aiteam.services.pricing import catalog_digest, catalog_files_state, checked_again, choose_catalog
from aiteam.storage.codex_usage_charges import CodexUsageChargeRepository
from aiteam.types import PricingCatalog, PricingCatalogChoice, PricingCatalogPeriod, PricingUsageCharge

logger = logging.getLogger(__name__)

# About 5 ms of computation, the interpreter's own turn length.
_BATCH = 200
# Launches are looked up on disk and in the database: not on every tick while a run goes on.
_LAUNCH_CHECK_SECONDS = 60.0


class CodexUsagePricer:
    """Prices one database's open responses; ``codex_home``: where their launches are looked up."""

    def __init__(self, db_url: str, codex_home: Path) -> None:
        self._db_url = db_url
        self._home = codex_home
        self._charges = CodexUsageChargeRepository(db_url)
        self._periods: list[PricingCatalogPeriod] = []
        self._catalog_problem: str | None = None
        self._noted_digest: str | None = None  # of the catalog file last noted
        self._noted_files: tuple | None = None  # the catalog files as they were then
        self._launches_checked: float | None = None

    async def run(self, *, deadline: float) -> int:
        """Price open responses until none is left or ``deadline`` passes; the number priced."""
        await self._note_catalog_in_use()
        if not self._periods:
            return 0
        done = 0
        while batch := await self._charges.to_price(self._periods[-1].in_use_from, limit=_BATCH):
            facts = await self._charges.counted([response.response_id for response in batch])
            requested = {item.response_id: item.requested_tier for item in batch if item.requested_tier is not None}
            charges = await asyncio.to_thread(charge_responses, facts, self._periods, requested)
            charged = {charge.response_id for charge in charges}
            # Entered together with its record, so this takes a record that can no longer be read.
            charges += [PricingUsageCharge(response_id=item.response_id, status="unpriced", tier_basis="assumed",
                                         catalog_from=self._periods[-1].in_use_from)
                        for item in batch if item.response_id not in charged]
            await self._charges.save(charges)
            done += len(charges)
            if time.monotonic() >= deadline:
                break
        if self._launches_checked is None or time.monotonic() - self._launches_checked >= _LAUNCH_CHECK_SECONDS:
            await self._settle_launches()
            self._launches_checked = time.monotonic()
        return done

    async def _note_catalog_in_use(self) -> None:
        """Learn of a catalog that came into use, whether with an upgrade or an automatic refresh.

        While the one in use cannot be read, the last one known stays in use: the file's
        next readable content is noted when it is first read. The latest one checked again
        (``checked_again``) stays in use and prices from now on, carrying its new check dates;
        the stored history keeps the dates it came into use with.
        """
        try:
            changed = await asyncio.to_thread(_changed_catalog, self._noted_files)
        except (OSError, ValueError) as error:
            problem = type(error).__name__
            if problem != self._catalog_problem:
                logger.warning("Price catalog unreadable (%s): the last one read, if any, stays in use", problem)
            self._catalog_problem = problem
        else:
            self._catalog_problem = None
            if changed is not None:
                files, choice, digest = changed
                if digest != self._noted_digest:
                    await self._note(choice, digest)
                self._noted_files = files
        await self._load_periods()

    async def _note(self, choice: PricingCatalogChoice, digest: str) -> None:
        """Note a catalog file not seen before, unless it is the latest one checked again."""
        await self._load_periods()
        if not await self._checked_again(choice.catalog):
            await self._charges.note_catalog(choice.catalog, digest, choice.origin, now=utc_now())
        self._noted_digest = digest

    async def _load_periods(self) -> None:
        self._periods += await self._charges.catalog_periods(
            after=self._periods[-1].in_use_from if self._periods else None)

    async def _checked_again(self, catalog: PricingCatalog) -> bool:
        """Whether ``catalog`` is the latest one known checked again; it then prices in its place."""
        latest = self._periods[-1] if self._periods else None
        if latest is None or not await asyncio.to_thread(checked_again, catalog, latest.catalog):
            return False
        self._periods[-1] = latest.model_copy(update={"catalog": catalog})
        return True

    async def _settle_launches(self) -> None:
        """Look up the launches of sessions with responses at an assumed tier; nothing else makes those final.

        One whose launch named a tier is priced at it, now or when a catalog has that
        price. One without a launch stays at the assumed tier, for good once
        ``LAUNCH_WAIT`` has passed. Where the lookup fails, nothing becomes final.
        """
        now = utc_now()
        sessions = await self._charges.sessions_without_tier(now)
        if not sessions:
            return
        try:
            evidence = await codex_exec_launch.load_launch_tier_evidence(
                self._db_url, codex_home=self._home, threads=sessions)
        except Exception as error:  # noqa: BLE001 - the amounts stay provisional; the next check asks again
            logger.warning("Codex launch tier evidence unavailable (%s)", type(error).__name__)
            return
        facts = await self._charges.recorded_without_tier({record.thread_id for record in evidence}, now)
        if requested := launch_tiers(facts, evidence):
            facts = await self._charges.counted(requested)
            await self._charges.save(await asyncio.to_thread(charge_responses, facts, self._periods, requested))
        await self._charges.settle_provisional(now - LAUNCH_WAIT)


def _changed_catalog(known: tuple | None) -> tuple[tuple, PricingCatalogChoice, str] | None:
    """The catalog in use with its files' state and its digest; None while they are as ``known``."""
    files = catalog_files_state()
    if files == known:
        return None
    choice = choose_catalog()
    return files, choice, catalog_digest(choice.catalog)

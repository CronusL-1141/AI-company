"""Completing the charges earlier versions left unfinished (``aiteam usage backfill``).

One version entered only responses that could still count in an open quota window, and
none kept the thread a charge counts under. The journal has what both lack: this finds
the responses without a charge, or with one that names no thread, and completes them by
the rules the recorder enters and prices by. It prices nothing: what it enters waits
for the running service like any other response.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field

from sqlalchemy import and_, bindparam, func, or_, select, update

from aiteam.services.codex_usage_charges import counted_once
from aiteam.services.codex_usage_rules import charged_response, own_response, owner_thread
from aiteam.storage.codex_usage_charges import enter_responses
from aiteam.storage.codex_usage_facts import decoded, ledger_rows
from aiteam.storage.connection import begin_write, get_session
from aiteam.storage.models import CodexUsageChargeModel, CodexUsageObservationModel
from aiteam.storage.partition import own
from aiteam.storage.pricing_usage_buckets import add_up
from aiteam.types import CodexUsageObservation

_Charge, _Fact = CodexUsageChargeModel, CodexUsageObservationModel


@dataclass
class ChargeCompletion:
    """Charges that got their thread, responses entered to be priced, and those left out, by reason."""

    named: int = 0
    entered: int = 0
    left_out: Counter[str] = field(default_factory=Counter)

    def add(self, other: ChargeCompletion) -> None:
        self.named += other.named
        self.entered += other.entered
        self.left_out.update(other.left_out)


class CodexChargeHistory:
    """The unfinished charges of one database."""

    def __init__(self, db_url: str) -> None:
        self._db_url = db_url

    async def unfinished(self) -> list[str]:
        """This node's responses without a charge, or with one that names no thread; oldest first.

        Oldest first keeps the responses completed together in few buckets.
        """
        query = select(_Fact.response_id).outerjoin(_Charge, _Charge.response_id == _Fact.response_id).where(
            own(_Fact.origin_node), _Fact.kind == "ledger", _Fact.response_id.is_not(None),
            _Fact.occurred_at.is_not(None),
            # One still waiting for its price gets its thread with it.
            or_(_Charge.response_id.is_(None), and_(_Charge.source_id.is_(None), _Charge.status != "awaiting")),
        ).group_by(_Fact.response_id).order_by(func.min(_Fact.occurred_at))
        async with get_session(self._db_url) as session:
            return list(await session.scalars(query))

    async def complete(self, response_ids: Collection[str], *, apply: bool) -> ChargeCompletion:
        """Complete these responses' charges, with the sums they are in, in one transaction; or say what it would do."""
        async with get_session(self._db_url) as session:
            charged = set(await session.scalars(
                select(_Charge.response_id).where(_Charge.response_id.in_(response_ids))))
            facts, _ = await decoded(session, ledger_rows(_Fact.response_id.in_(response_ids)).order_by(_Fact.seq))
        threads = {fact.response_id: thread for fact in counted_once(facts)
                   if fact.response_id in charged and (thread := owner_thread(fact))}
        missing: dict[str, CodexUsageObservation] = {}
        for _, fact in facts:
            if fact.response_id not in charged and charged_response(fact):
                missing.setdefault(fact.response_id, fact)
        if apply and (threads or missing):
            await self._write(threads, list(missing.values()))
        left_out = {fact.response_id: "other_provider" if own_response(fact) else "copy"
                    for _, fact in facts if fact.response_id not in charged and fact.response_id not in missing}
        return ChargeCompletion(len(threads), len(missing), Counter(left_out.values()))

    async def _write(self, threads: dict[str, str], missing: list[CodexUsageObservation]) -> None:
        name_thread = update(_Charge).where(
            _Charge.response_id == bindparam("charged_id"), _Charge.source_id.is_(None),
        ).values(source_id=bindparam("thread"))
        async with get_session(self._db_url) as session:
            await begin_write(session)
            await enter_responses(session, missing)
            if threads:
                await (await session.connection()).execute(
                    name_thread, [{"charged_id": key, "thread": thread} for key, thread in threads.items()])
                await add_up(session, threads)

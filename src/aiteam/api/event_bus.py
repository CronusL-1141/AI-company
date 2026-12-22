"""AI Team OS — Unified event bus."""

from __future__ import annotations

import logging
from datetime import datetime
from functools import partial

from aiteam.api.ws.manager import ws_manager
from aiteam.api.ws.protocol import WSEvent
from aiteam.clock import utc_now
from aiteam.config import settings as cfg
from aiteam.integrations.notifier import send_webhook
from aiteam.storage.connection import after_commit
from aiteam.storage.repository import StorageRepository
from aiteam.types import Event, EventType

logger = logging.getLogger(__name__)


async def broadcast(event_type: str, data: dict, *, timestamp: datetime | None = None) -> None:
    """Refresh connected clients after a committed change without writing a second ledger entry.

    Inside a unit of work (aiteam.storage.connection) it goes out once that has committed.
    """
    try:
        event = WSEvent(channel=event_type, event_type=event_type, data=data, timestamp=timestamp or utc_now())
    except Exception:
        logger.warning("WS broadcast failed for %s", event_type, exc_info=True)
        return
    send = partial(_send, event)
    if not after_commit(send):
        await send()


async def _send(event: WSEvent) -> None:
    try:
        await ws_manager.broadcast_event(event)
    except Exception:
        logger.warning("WS broadcast failed for %s", event.event_type, exc_info=True)


class EventBus:
    """Unified event emitter — persists to DB and broadcasts via WS simultaneously."""

    def __init__(self, repo: StorageRepository) -> None:
        self._repo = repo

    async def emit(
        self,
        event_type: str,
        source: str,
        data: dict,
        entity_id: str | None = None,
        entity_type: str | None = None,
        state_snapshot: dict | None = None,
        timestamp: datetime | None = None,
        event_id: str | None = None,
        tell: bool = True,
    ) -> Event | None:
        """Emit an event: 1) write to database 2) broadcast via WS and notify.

        Inside a unit of work (aiteam.storage.connection) 2) waits for its commit.

        Args:
            event_type: Event type (e.g. "team.created").
            source: Event source (e.g. "team:<id>").
            data: Event payload data.
            entity_id: ID of the primary entity involved (task/agent/team/meeting).
            entity_type: Entity type label: "task" / "agent" / "team" / "meeting".
            state_snapshot: Trimmed key fields of entity state at event time.
                            Keep small: include only id, status, title, assigned_to etc.
            timestamp: When it happened, if not now (a redelivered hook event
                       carries its original time).
            event_id: The id to store it under, for an event that can come more than
                      once: with one there already, nothing is written and nobody told.
                      Such an event has no state_snapshot.
            tell: False for an event that is recorded long after it happened: 2) is left out.

        Returns:
            The persisted Event object; None when ``event_id`` was there already.
        """
        if event_id is None:
            event = await self._repo.create_event(
                event_type, source, data,
                entity_id=entity_id,
                entity_type=entity_type,
                state_snapshot=state_snapshot,
                **({"timestamp": timestamp} if timestamp is not None else {}),
            )
        else:
            event = Event(id=event_id, type=EventType(event_type), source=source, data=data,
                          entity_id=entity_id, entity_type=entity_type, timestamp=timestamp or utc_now())
            if not await self._repo.create_event_once(
                event_id, event_type, source, data, entity_id=entity_id, entity_type=entity_type,
                timestamp=event.timestamp,
            ):
                return None
        if tell:
            announce = partial(_announce, event_type, source, data, event.timestamp)
            if not after_commit(announce):
                await announce()
        return event


async def _announce(event_type: str, source: str, data: dict, timestamp: datetime) -> None:
    """Tell the browsers about a stored event, and the webhook if it is one it wants."""
    await broadcast(event_type, data, timestamp=timestamp)
    webhook_url = cfg.SLACK_WEBHOOK_URL
    if webhook_url and event_type in cfg.NOTIFICATION_EVENTS:
        try:
            message = f"[{event_type}] {source}: {data}"
            await send_webhook(
                webhook_url,
                message,
                metadata={"event_type": event_type, "source": source},
            )
        except Exception:
            logger.warning("Notification dispatch failed for %s", event_type, exc_info=True)

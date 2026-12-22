"""What OS adds after a Claude Code tool call besides recording it.

Two hook processes on PostToolUse did this before. Both read the payload as Claude Code
sent it: the record's copy is cut, and a report or an Agent result can be longer.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from aiteam.api.language import session_language
from aiteam.hooks import agent_watermark, deep_review_link
from aiteam.sync.routing import call_app

logger = logging.getLogger(__name__)


async def watermark(payload: dict) -> agent_watermark.Said:
    """How full the sub-agent's context is, said when it delivers or crosses the hand-off line.

    Reads the end of the sub-agent's transcript, hence the thread; the session's config
    folder is bound there too, for its language setting.
    """
    return await asyncio.to_thread(
        agent_watermark.on_post_tool, payload, lambda said: session_language(said.get("cwd")))


async def link_deep_review(payload: dict, app: Any) -> None:
    """Link a deep-review report just saved with report_save to its review; anything else is ignored.

    Asked of ``app`` as the request the hook process sent: the review is a shared row,
    which on a synced edge only the route's own path (aiteam.sync.edge) may write.
    """
    review_id, _repo_id, report_id, content = deep_review_link._extract_anchors(payload)
    if not review_id or not report_id:
        return
    status, _headers, answer = await call_app(
        app, "POST", f"/api/ecosystem/deep_reviews/{review_id}/link_report",
        headers={"content-type": "application/json"},
        body=json.dumps(deep_review_link._build_link_payload(report_id, content)).encode())
    if status >= 400:
        logger.warning("deep-review report %s was not linked to %s: %d %.200r", report_id, review_id, status, answer)

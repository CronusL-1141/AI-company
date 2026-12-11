"""AI Team OS — Settings routes (wake config, webhook config, etc.)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Body, Depends
from pydantic import BaseModel

import aiteam.config.settings as cfg_module
from aiteam.api import settings_file
from aiteam.api.deps import get_repository
from aiteam.api.language import resolve_language
from aiteam.api.wake_push import status as wake_status
from aiteam.api.wake_push import switches as wake_switches
from aiteam.clock import utc_now
from aiteam.paths import os_data_dir
from aiteam.storage.repository import StorageRepository
from aiteam.storage.wake_push import WakePushStore
from aiteam.types import HarnessId, RouteSurface

router = APIRouter(prefix="/api/settings", tags=["settings"])
# Sync face of these routes (aiteam.sync.surface): Settings of this machine's installation.
ROUTE_SURFACE = RouteSurface.local()


@router.get("/language")
async def get_language(
    cwd: str | None = None,
    host: Literal["cc", "codex", "system"] = "system",
    fallback_language: str | None = None,
) -> dict:
    """Read the shared language mode; an unscoped Dashboard follows the system."""
    return await resolve_language(cwd=cwd, host=host, fallback_language=fallback_language)


@router.put("/language")
async def put_language(
    mode: Annotated[Literal["follow", "zh", "en"], Body(embed=True)],
    cwd: str | None = None,
    host: Literal["cc", "codex", "system"] = "system",
    fallback_language: str | None = None,
) -> dict:
    """Persist a global override, or restore host/system preference with follow."""
    await asyncio.to_thread(settings_file.update_config, {"language_mode": mode})
    return await resolve_language(cwd=cwd, host=host, fallback_language=fallback_language)


class WakeConfig(BaseModel):
    interval: str  # "10m" | "30m" | "1h" | "off"
    prompt_template: str
    autonomy_level: str  # "full" | "consult" | "readonly"


@router.get("/wake-config")
async def get_wake_config() -> dict:
    """Read the shared settings file: the language mode, plus three wake fields
    (interval, prompt_template, autonomy_level) that nothing acts on since the
    scheduled wakes were retired."""
    return await asyncio.to_thread(settings_file.load_config)


@router.put("/wake-config")
async def put_wake_config(body: WakeConfig) -> dict:
    """Store the three wake fields (interval, prompt_template, autonomy_level). They are
    kept but nothing acts on them since the scheduled wakes were retired: setting an
    interval schedules nothing."""
    config = body.model_dump()
    await asyncio.to_thread(settings_file.update_config, config)
    return {"ok": True, "config": config}


# ============================================================
# Wake push switches (docs/wake-layer-relocation-design.md section 7)
# ============================================================


class WakePushSwitches(BaseModel):
    """The switches to change; one left out keeps its value."""

    cc_enabled: bool | None = None
    codex_enabled: bool | None = None


async def _wake_push_status(repo: StorageRepository) -> dict:
    config = await asyncio.to_thread(settings_file.load_config)
    return await wake_status.report(WakePushStore(repo.db_url), config, utc_now())


@router.get("/wake-push")
async def get_wake_push(repo: StorageRepository = Depends(get_repository)) -> dict:
    """Each host's wake push switch, availability (and why not), the last day's stages and health."""
    return await _wake_push_status(repo)


@router.put("/wake-push")
async def put_wake_push(body: WakePushSwitches, repo: StorageRepository = Depends(get_repository)) -> dict:
    """Turn a host's wake push on or off: written to the settings file first, then in effect.

    Not a tool and not part of os_config_change: an agent cannot switch wake push.
    """
    changes = {host: value for host, value in ((HarnessId.CLAUDE_CODE, body.cc_enabled),
                                               (HarnessId.CODEX, body.codex_enabled)) if value is not None}
    if changes:
        await asyncio.to_thread(wake_switches.store_switches, changes, utc_now())
    return await _wake_push_status(repo)


# ============================================================
# Webhook / Slack notification config
# ============================================================

def _webhook_config_path() -> Path:
    return os_data_dir() / "webhook_config.json"


_DEFAULT_WEBHOOK_CONFIG: dict = {
    "slack_webhook_url": "",
    "notification_events": ["task.completed", "task.failed", "briefing.added"],
}


def _load_webhook_config() -> dict:
    try:
        return json.loads(_webhook_config_path().read_text(encoding="utf-8"))
    except Exception:
        pass
    return dict(_DEFAULT_WEBHOOK_CONFIG)


def _save_webhook_config(config: dict) -> None:
    _webhook_config_path().write_text(
        json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    # Sync into the live settings module so EventBus picks up changes without restart
    cfg_module.SLACK_WEBHOOK_URL = config.get("slack_webhook_url", "")
    cfg_module.NOTIFICATION_EVENTS = config.get(
        "notification_events", list(_DEFAULT_WEBHOOK_CONFIG["notification_events"])
    )


class WebhookConfig(BaseModel):
    slack_webhook_url: str
    notification_events: list[str] = ["task.completed", "task.failed", "briefing.added"]


@router.get("/webhook")
async def get_webhook_config() -> dict:
    """Get current Slack/webhook notification configuration."""
    config = _load_webhook_config()
    # Mask URL for display — only show if non-empty
    display = dict(config)
    if display.get("slack_webhook_url"):
        display["slack_webhook_url_configured"] = True
    else:
        display["slack_webhook_url_configured"] = False
    return display


@router.put("/webhook")
async def put_webhook_config(body: WebhookConfig) -> dict:
    """Update Slack/webhook notification configuration.

    Set slack_webhook_url to an empty string to disable notifications.
    """
    config = body.model_dump()
    _save_webhook_config(config)
    return {"ok": True, "notification_events": config["notification_events"]}


@router.delete("/webhook")
async def delete_webhook_config() -> dict:
    """Disable Slack/webhook notifications by clearing the webhook URL."""
    config = _load_webhook_config()
    config["slack_webhook_url"] = ""
    _save_webhook_config(config)
    return {"ok": True, "message": "Webhook URL cleared — notifications disabled."}


class SendNotificationRequest(BaseModel):
    message: str
    urgency: str = "medium"


@router.post("/webhook/send")
async def post_send_notification(body: SendNotificationRequest) -> dict:
    """Manually send a notification message to the configured Slack webhook.

    Returns an error if no webhook URL is configured.
    """
    from aiteam.integrations.notifier import send_webhook

    url = cfg_module.SLACK_WEBHOOK_URL
    if not url:
        # Try loading persisted config in case module default was never overridden
        persisted = _load_webhook_config()
        url = persisted.get("slack_webhook_url", "")
        if url:
            cfg_module.SLACK_WEBHOOK_URL = url

    if not url:
        return {
            "ok": False,
            "error": "No webhook URL configured. Use PUT /api/settings/webhook first.",
        }

    ok = await send_webhook(url, body.message, metadata={"urgency": body.urgency})
    return {"ok": ok, "message": body.message if ok else "Delivery failed — check server logs."}

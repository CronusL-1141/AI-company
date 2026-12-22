"""Own independent usage recording and account monitoring in the OS API."""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request

from aiteam.api.exit_writes import write_or_abandon
from aiteam.services.account_monitor import AccountMonitorRunner
from aiteam.services.codex_usage_recorder import CodexUsageRecorder
from aiteam.storage.account_monitor import MonitorRepository
from aiteam.storage.codex_usage_journal import CodexUsageJournalRepository
from aiteam.storage.usage_buckets import UsageBucketStore

_logger = logging.getLogger(__name__)


def get_usage_recorder(request: Request) -> CodexUsageRecorder | None:
    """What reads this machine's session logs, when the API runs it."""
    return getattr(request.app.state, "codex_usage_recorder", None)


def _new_recorder(db_url: str) -> CodexUsageRecorder | None:
    """None where the Codex home cannot be resolved (a "~user" naming no user): recording is optional."""
    try:
        return CodexUsageRecorder(CodexUsageJournalRepository(db_url), buckets=UsageBucketStore(db_url))
    except Exception as error:  # noqa: BLE001 - the API is up without it
        _logger.warning("Codex usage recorder unavailable (%s)", type(error).__name__)
        return None


@asynccontextmanager
async def account_monitor_lifespan(app: FastAPI, db_url: str):
    repository = MonitorRepository(db_url)
    await repository.init_db()
    recorder = _new_recorder(db_url)
    # Due rounds without local Codex activity are skipped, which the recorder tells from the logs.
    runner = AccountMonitorRunner(repository, activity_probe=None if recorder is None else recorder.active_since)
    app.state.account_monitor_runner = runner
    app.state.codex_usage_recorder = recorder
    try:
        if recorder is not None:
            try:
                await recorder.start()
            except Exception as error:
                recorder.last_error = type(error).__name__
                _logger.warning("Codex usage recorder startup failed (%s)", type(error).__name__)
        await runner.start()
        yield runner
    finally:
        # Both loops write to the database; a stop that would wait out the lock is left
        # at the exit budget (aiteam.api.exit_writes).
        stops = {"account_monitor": runner.stop()}
        if recorder is not None:
            stops["codex_usage_recorder"] = recorder.stop()
        try:
            await write_or_abandon(stops)
        finally:
            app.state.account_monitor_runner = None
            app.state.codex_usage_recorder = None

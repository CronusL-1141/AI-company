"""Own independent usage recording and account monitoring in the OS API."""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from aiteam.services.account_monitor import AccountMonitorRunner
from aiteam.services.codex_activity import active_since
from aiteam.services.codex_usage_recorder import CodexUsageRecorder
from aiteam.storage.account_monitor import MonitorRepository
from aiteam.storage.codex_usage_journal import CodexUsageJournalRepository
from aiteam.storage.usage_buckets import UsageBucketStore


@asynccontextmanager
async def account_monitor_lifespan(app: FastAPI, db_url: str):
    repository = MonitorRepository(db_url)
    await repository.init_db()
    # Due rounds without local Codex activity are skipped (codex_activity).
    runner = AccountMonitorRunner(repository, activity_probe=active_since)
    app.state.account_monitor_runner = runner
    recorder = None
    try:
        # Recording is optional: a Codex home that cannot be resolved (a "~user" naming no
        # user) or a failed start leaves the API up without it.
        try:
            recorder = CodexUsageRecorder(CodexUsageJournalRepository(db_url), buckets=UsageBucketStore(db_url))
            app.state.codex_usage_recorder = recorder
            await recorder.start()
        except Exception as error:
            if recorder is not None:
                recorder.last_error = type(error).__name__
            logging.getLogger(__name__).warning("Codex usage recorder startup failed (%s)", type(error).__name__)
        await runner.start()
        yield runner
    finally:
        try:
            if recorder is not None:
                await recorder.stop()
        finally:
            try:
                await runner.stop()
            finally:
                app.state.account_monitor_runner = None
                app.state.codex_usage_recorder = None

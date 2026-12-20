"""Every package reader of the Codex home agrees with aiteam.paths.codex_home().

The path section of hook_core resolves CODEX_HOME once (``~`` expanded, blank is
unset); a reader that parses the variable itself finds one home while the hooks
and the installer write another. Each case below sets a spelling that used to
split them and asks each reader where it looks.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from testlib import unhurried_detectors, use_home

from aiteam import paths
from aiteam.cli.commands.external_exec_cmd import _spool_path
from aiteam.services import codex_rollout_usage
from aiteam.services.codex_usage_recorder import CodexUsageRecorder
from aiteam.services.notices import install_kind
from aiteam.services.notices import ledger as notice_ledger
from aiteam.services.notices.detectors import NoDataError, codex_copies, host_versions
from aiteam.storage.codex_usage_journal import CodexUsageJournalRepository
from aiteam.storage.engine_pool import engine_pool
from aiteam.storage.repository import StorageRepository
from unit.notices.test_host_contract_api import NEWER, SERVED, _codex
from unit.services.test_codex_usage_journal import encode, ledger, source

SPELLINGS = ["tilde", "padded", "blank"]


@pytest.fixture(params=SPELLINGS)
def home(request, tmp_path, monkeypatch):
    """The home aiteam.paths resolves this case's CODEX_HOME spelling to, created."""
    use_home(monkeypatch, tmp_path)
    value = {"tilde": "~/codex-tilde", "padded": f"  {tmp_path / 'codex-padded'}  ", "blank": "   "}[request.param]
    monkeypatch.setenv("CODEX_HOME", value)
    resolved = paths.codex_home()
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def test_the_spellings_resolve_inside_the_test_home(home, tmp_path):
    assert home.is_relative_to(tmp_path)


@pytest.mark.skipif(os.name == "nt", reason="external-exec's ledger is opened with POSIX-only O_NOFOLLOW")
def test_external_exec_spool_lives_in_the_resolved_home(home):
    assert _spool_path(None) == home / "data/ai-team-os/external-exec.db"


def test_rollout_reader_uses_the_resolved_home(home):
    assert codex_rollout_usage.resolve_codex_home() == home.resolve()


async def test_usage_recorder_reads_the_resolved_home(home, tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'recorder.db'}"
    repository = CodexUsageJournalRepository(url)
    await repository.init_db()
    source(home, encode(ledger()))
    recorder = CodexUsageRecorder(repository)
    try:
        assert (await recorder.run_once())["observations_seen"] == 1
    finally:
        await recorder.stop()
        await engine_pool.get_engine(url).dispose()


def test_install_kind_reads_the_receipt_in_the_resolved_home(home):
    receipt = home / "hooks" / install_kind.CODEX_OBSERVER_DIRNAME / install_kind.CODEX_RECEIPT_NAME
    receipt.parent.mkdir(parents=True)
    receipt.write_text(json.dumps({"schema": 1, "aiteam_version": "9.8.7"}), encoding="utf-8")
    result = install_kind.detect_sync("codex")
    assert result.kind == "codex" and result.version == "9.8.7"


async def test_explicit_notice_check_uses_the_registered_observer_in_the_resolved_home(home, tmp_path, monkeypatch):
    unhurried_detectors(monkeypatch)
    _codex(home, "9.8.7", NEWER)
    repo = StorageRepository(f"sqlite+aiosqlite:///{tmp_path / 'notices.db'}")
    await repo.init_db()
    try:
        await notice_ledger.refresh(repo, host="codex", registry=[host_versions.HostVersionsDetector()])
        [finding], _ = await repo.list_notices(catalog_ids=[host_versions.CATALOG_ID])
        assert finding.variant == "service" and finding.params == {"mine": str(NEWER), "other": str(SERVED)}
    finally:
        await engine_pool.get_engine(repo.db_url).dispose()


def test_codex_copies_judges_the_resolved_home(home):
    # Native keys an explicit home by its canonical path and the default as spelled.
    default = home == Path(os.path.expanduser(paths.CODEX_DEFAULT_HOME))
    assert codex_copies.codex_home() == (home if default else home.resolve())


def test_codex_copies_still_refuses_a_configured_home_that_is_missing(tmp_path, monkeypatch):
    use_home(monkeypatch, tmp_path)
    monkeypatch.setenv("CODEX_HOME", "~/absent-codex-home")
    with pytest.raises(NoDataError):
        codex_copies.codex_home()


@pytest.mark.skipif(os.name == "nt", reason='Windows expands any "~user" from USERPROFILE, so it always resolves')
async def test_an_unresolvable_codex_home_leaves_the_api_lifespan_up(tmp_path, monkeypatch):
    from fastapi import FastAPI

    from aiteam.api import account_monitor_lifecycle
    from aiteam.services.account_monitor import AccountMonitorRunner

    async def no_start(self):
        return None

    monkeypatch.setattr(AccountMonitorRunner, "start", no_start)  # no background rounds in a unit test
    monkeypatch.setenv("CODEX_HOME", "  ~qf2-no-such-user/codex  ")
    app = FastAPI()
    url = f"sqlite+aiosqlite:///{tmp_path / 'lifespan.db'}"
    try:
        async with account_monitor_lifecycle.account_monitor_lifespan(app, url) as runner:
            assert app.state.account_monitor_runner is runner
            assert getattr(app.state, "codex_usage_recorder", None) is None  # recording is off, the API is up
    finally:
        await engine_pool.get_engine(url).dispose()

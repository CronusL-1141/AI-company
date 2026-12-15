"""Each host is told only about itself (task 5b7fbaea, docs/user-notice-design.md §5.3).

E13 codex_copy_stale reaches Codex sessions only. E16 codex_untrusted reaches no session (it is
listed on demand). Findings go through the production catalog and
ledger, and each host's session reads what another request stored.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from aiteam.services.notices import ledger
from aiteam.services.notices.catalog import CATALOG, render_entry
from aiteam.services.notices.detectors import Finding
from aiteam.types import NoticeStatus

from .conftest import StubDetector, request

E13_VARIANTS = sorted(CATALOG["codex_copy_stale"].variants)


@pytest.mark.parametrize("variant", E13_VARIANTS, ids=lambda variant: variant or "default")
async def test_codex_copy_stale_reaches_codex_sessions_only(repo, variant):
    stub = StubDetector("copies", ["codex_copy_stale"], [Finding(
        catalog_id="codex_copy_stale", key="codex_copy_stale:abcd1234", variant=variant, params={"n": 2},
    )], timing=("session_start",))
    # A Claude Code start runs the detector (the Dashboard stays current) but shows nothing.
    cc = await ledger.pending(repo, request(host="cc", session="c1"), registry=[stub])
    assert cc.user_text == "" and cc.delivery_ids == [] and "Codex" not in cc.model_text
    [row] = (await repo.list_notices(key_prefix="codex_copy_stale:"))[0]
    assert row.status == NoticeStatus.ACTIVE
    again = await ledger.pending(repo, request(host="cc", session="c2"), registry=[])
    assert again.user_text == ""

    codex = await ledger.pending(repo, request(host="codex", session="x1"), registry=[])
    expected = render_entry(CATALOG["codex_copy_stale"], variant=variant, language="en", host="codex",
                            params={"n": 2}).plain
    assert expected in codex.user_text and len(codex.delivery_ids) == 1
    assert 'Tell Codex "' in codex.user_text


@pytest.mark.parametrize("variant", sorted(CATALOG["codex_untrusted"].variants), ids=lambda v: v or "default")
async def test_codex_untrusted_reaches_no_session(repo, variant):
    """E16 is listed on demand only: Codex asks for the review itself, Claude Code is not told."""
    stub = StubDetector("trust", ["codex_untrusted"], [Finding(
        catalog_id="codex_untrusted", key="codex_untrusted:abcd1234", variant=variant,
    )], timing=("session_start", "prompt"))
    for host in ("cc", "codex"):
        start = await ledger.pending(repo, request(host=host, session=f"{host}-1"), registry=[stub])
        prompt = await ledger.pending(repo, request(
            host=host, session=f"{host}-1", event="UserPromptSubmit", emitted=start.delivery_ids,
        ), registry=[stub])
        for response in (start, prompt):
            assert response.user_text == "" and response.delivery_ids == [], host
            assert "/hooks" not in response.model_text, host
    [row] = (await repo.list_notices(key_prefix="codex_untrusted:"))[0]
    assert row.status == NoticeStatus.ACTIVE  # still listed for a diagnosis


@pytest.mark.parametrize("catalog_id", ["codex_copy_stale", "codex_untrusted"], ids=str)
async def test_a_line_shown_before_the_move_is_not_repeated_on_the_old_host(repo, monkeypatch, catalog_id):
    """A Claude Code resume that showed E13/E16 under the old catalog: the next prompt does not repeat it."""
    current = CATALOG[catalog_id]
    stub = StubDetector("s", [catalog_id], [Finding(
        catalog_id=catalog_id, key=f"{catalog_id}:abcd1234", params={"n": 2} if "n" in current.params else {},
    )], timing=("session_start",))
    monkeypatch.setitem(CATALOG, catalog_id, replace(
        current, hosts=frozenset({"cc"}), render_at=frozenset({"session_start"}),
    ))
    resumed = await ledger.pending(repo, request(host="cc", source="resume"), registry=[stub])
    assert len(resumed.delivery_ids) == 1  # unreliable channel, no transcript: a repeat candidate
    monkeypatch.setitem(CATALOG, catalog_id, current)
    prompt = await ledger.pending(repo, request(event="UserPromptSubmit", emitted=resumed.delivery_ids), registry=[])
    assert prompt.user_text == "" and prompt.delivery_ids == []

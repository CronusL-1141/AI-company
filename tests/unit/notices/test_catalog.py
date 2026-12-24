"""Catalog completeness and shape (docs/user-notice-design.md §5.3, §9.1).

Every entry and every variant must exist in Chinese and English for the user
line and any model note, fit 160 columns at its widest, carry no
Markdown/URL/backticks, and (for action and decision items) tell the user what
to do. Test ids are the entry ids, never the texts.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from testlib import channel_framing

from aiteam.services.notices import render
from aiteam.services.notices.catalog import (
    CATALOG,
    CATALOG_ENTRIES,
    CODEX_PENDING_MAX,
    DEDUP,
    DESIGN_NUMBER,
    HOSTS,
    RENDER_AT,
    codex_pending_suffix,
    render_entry,
)
from aiteam.services.notices.delivery import PUSHED
from aiteam.types import NoticeColor, NoticeKind

VARIANTS = [(entry, variant) for entry in CATALOG_ENTRIES for variant in entry.variants]
IDS = [f"{entry.id}[{variant or 'default'}]" for entry, variant in VARIANTS]
ENTRY_IDS = [entry.id for entry in CATALOG_ENTRIES]
USER_ONLY = {"wake_push_intro", "wake_push_degraded"}
WIDE = "中"  # East Asian Width W: 2 columns
# Codex shows one item line and appends how many others are pending (render_entry's
# pending_count, §4.2): its widest line carries the widest suffix, the capped count ("99+").
CODEX_PENDING_WORST = CODEX_PENDING_MAX + 1


def _pending(entry, host: str) -> int:
    """The pending count of a line's widest rendering: the suffix only where Codex shows the entry.

    An immediate line is not given by the ledger, which counts what else is pending: it never has one.
    """
    counted = "codex" in entry.hosts and "immediate" not in entry.render_at
    return CODEX_PENDING_WORST if host == "codex" and counted else 0


def _params(entry, char):
    return {name: char * limit for name, limit in entry.params.items()}


def test_forty_active_entries_in_design_order():
    """New entries are appended, so the E numbers of existing ones never move."""
    assert len(CATALOG_ENTRIES) == 40
    assert len(CATALOG) == 40
    assert CATALOG_ENTRIES[0].id == "api_down" and CATALOG_ENTRIES[22].id == "more_pending"
    assert CATALOG_ENTRIES[23].id == "api_starting"
    # docs/config-dir-compat-design.md §5.3 (E25-E29)
    assert [entry.id for entry in CATALOG_ENTRIES[24:29]] == [
        "data_dir_missing", "data_dir_conflict", "data_dir_split", "data_dir_legacy", "data_dir_migrating",
    ]
    # E30: the workflow backup could not keep some files
    assert CATALOG_ENTRIES[29].id == "asset_backup_attention"
    # E31: multi-host sync, an identity refused at startup
    assert CATALOG_ENTRIES[30].id == "sync_identity_refused"
    # E32: feedback to the OS maintainers can be given in a session (said once per host)
    assert CATALOG_ENTRIES[31].id == "feedback_intro"
    # E33: a project's composed agents lag behind the installed template sources (said once per set)
    assert CATALOG_ENTRIES[32].id == "project_agents_behind"
    # E34, E35: the ledger, or the start brief, failed twice across prompts (session-brief-slim-design §10.3.10)
    assert [entry.id for entry in CATALOG_ENTRIES[33:35]] == ["notices_delayed", "context_delayed"]
    assert "channel_shared_mention" not in CATALOG
    assert DESIGN_NUMBER["channel_shared_mention"] == "E36"
    assert [(entry.id, DESIGN_NUMBER[entry.id]) for entry in CATALOG_ENTRIES[35:]] == [
        ("wake_push_intro", "E37"), ("wake_push_degraded", "E38"), ("session_launch_intro", "E39"),
        ("legacy_startup_entry", "E40"), ("tool_events_blocked", "E41"),
    ]


def test_only_the_pending_decisions_are_said_again_in_every_context():
    """Maintainer ruling 11-29 (design §17.2): per_context is for E08 alone this time.

    Moving another entry to it is one word in the catalog, decided entry by entry.
    """
    assert [entry.id for entry in CATALOG_ENTRIES if entry.dedup == "per_context"] == ["decisions_pending"]


def test_the_design_unit_table_lists_every_pushed_entry_under_its_dedup():
    """docs/user-notice-design.md §17.2 maps each entry the ledger pushes to its delivery unit.

    The catalog's ``dedup`` is what runs; the table is where a reader looks it up.
    Entries the ledger never pushes (local, immediate, demand, the summary line) are
    in neither.
    """
    design = (Path(__file__).resolve().parents[3] / "docs" / "user-notice-design.md").read_text(encoding="utf-8")
    section = design.split("### 17.2 ", 1)[1].split("\n### ", 1)[0]
    documented: dict[str, set[str]] = {}
    for line in section.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) == 4 and cells[0].startswith("`") and cells[0] != "`dedup`":  # not the header
            documented[cells[0].strip("`")] = set(re.findall(r"E\d\d", cells[3]))
    in_catalog: dict[str, set[str]] = {}
    for entry in CATALOG_ENTRIES:
        if entry.ledger and entry.render_at & PUSHED:
            unit = "cooldown:N" if entry.cooldown_hours is not None else entry.dedup
            in_catalog.setdefault(unit, set()).add(DESIGN_NUMBER[entry.id])
    assert documented == in_catalog


@pytest.mark.parametrize("entry", CATALOG_ENTRIES, ids=ENTRY_IDS)
def test_entry_fields_use_the_declared_vocabulary(entry):
    assert entry.hosts <= HOSTS and entry.hosts
    assert entry.render_at <= RENDER_AT and entry.render_at
    assert entry.dedup in DEDUP or entry.cooldown_hours
    assert entry.clear in ("auto", "user_ack", "once", "superseded") or entry.ttl_seconds
    assert "" in entry.variants
    assert entry.local == bool(entry.render_at & {"local", "immediate"})
    assert entry.tail_params <= set(entry.params) and entry.block_params <= set(entry.params)


@pytest.mark.parametrize(("entry", "variant"), VARIANTS, ids=IDS)
def test_every_variant_has_both_languages_for_user_and_model(entry, variant):
    texts = entry.variants[variant]
    if entry.id in USER_ONLY:
        assert texts.model is None
        assert not entry.tell_model_when_held
    else:
        assert texts.model is not None
    for language in ("zh", "en"):
        assert texts.user[language].strip(), language
        assert not texts.user[language].startswith(render.PREFIX)
        if texts.model is not None:
            assert texts.model[language].strip(), language


@pytest.mark.parametrize(("entry", "variant"), VARIANTS, ids=IDS)
def test_placeholders_are_declared(entry, variant):
    texts = entry.variants[variant]
    allowed = set(entry.params) | {"assistant", "host_app"}
    for language in ("zh", "en"):
        assert render.template_fields(texts.user[language]) <= allowed - entry.block_params
        if texts.model is not None:
            assert render.template_fields(texts.model[language]) <= allowed | {"line"}


@pytest.mark.parametrize(("entry", "variant"), VARIANTS, ids=IDS)
@pytest.mark.parametrize("host", ["cc", "codex"])
@pytest.mark.parametrize("language", ["zh", "en"])
def test_rendered_lines_fit_and_stay_plain(entry, variant, host, language):
    for char in ("a", WIDE):
        result = render_entry(entry, variant=variant, language=language, host=host,
                              params=_params(entry, char), entrypoint="cli", pending_count=_pending(entry, host))
        assert result.plain.startswith(render.PREFIX)
        assert "\n" not in result.plain
        assert render.display_width(result.line) <= render.MAX_WIDTH
        assert "{" not in result.plain and "}" not in result.plain
        for banned in ("**", "`", "](", "http"):
            assert banned not in result.plain
        assert render.template_fields(result.model) == set()
        if language == "en":
            assert "—" not in result.plain and "—" not in result.model


@pytest.mark.parametrize(("entry", "variant"), VARIANTS, ids=IDS)
def test_ascii_parameters_at_their_limit_need_no_shrinking(entry, variant):
    """The column budget in §6 holds for realistic (half-width) values."""
    for language in ("zh", "en"):
        for host in ("cc", "codex"):
            values = {"assistant": render.ASSISTANT[host], "host_app": render.HOST_APP[host]}
            values.update({name: "a" * limit for name, limit in entry.params.items()
                           if name not in entry.block_params})
            pending = _pending(entry, host)
            suffix = codex_pending_suffix(language, pending) if pending else ""
            natural = render.PREFIX + render.fill(entry.variants[variant].user[language] + suffix, values)
            assert render.display_width(natural) <= render.MAX_WIDTH, (language, host)


def test_a_codex_line_caps_the_pending_count_and_still_fits():
    """Past the cap the suffix says 99+: a hundred pending behind E32 keeps the line within 160 columns.

    The ledger passes the real count (§4.2); a line over 160 columns is dropped by the hook.
    """
    entry = CATALOG["feedback_intro"]
    for language, ending in (("zh", "；另有 99+ 项"), ("en", "; 99+ more pending")):
        line = render_entry(entry, language=language, host="codex", pending_count=100)
        assert line.plain.endswith(ending) and line.width <= render.MAX_WIDTH, (language, line.width)
    assert codex_pending_suffix("en", CODEX_PENDING_MAX) == "; 99 more pending"


def test_kind_to_colour_mapping():
    assert render.KIND_COLOR == {
        NoticeKind.STATUS: NoticeColor.DEFAULT,
        NoticeKind.ACTION: NoticeColor.YELLOW,
        NoticeKind.DECISION: NoticeColor.YELLOW,
        NoticeKind.BLOCKED: NoticeColor.RED,
        NoticeKind.DONE: NoticeColor.GREEN,
    }
    for entry in CATALOG_ENTRIES:
        assert entry.color == render.KIND_COLOR[entry.kind]


@pytest.mark.parametrize(("entry", "variant"), [
    pair for pair in VARIANTS if pair[0].kind in (NoticeKind.ACTION, NoticeKind.DECISION)
], ids=[i for i, pair in zip(IDS, VARIANTS) if pair[0].kind in (NoticeKind.ACTION, NoticeKind.DECISION)])
def test_action_and_decision_items_tell_the_user_what_to_do(entry, variant):
    texts = entry.variants[variant]
    if entry.id == "host_version_mismatch" and variant in (
        "client_cc_package", "client_codex_package", "client_codex_package_mirror",
    ):
        assert "在桌面应用中查看更新" in texts.user["zh"]
        assert "Check the desktop app for updates" in texts.user["en"]
        return
    if entry.id == "tool_events_blocked":  # what to change, in the user's own settings or install
        steps = {"zh": ("重开会话", "重新运行 OS 安装", "运行 aiteam-app desktop repair"),
                 "en": ("reopen the session", "rerun the OS installer", "run aiteam-app desktop repair")}
        for language, phrases in steps.items():
            assert any(phrase in texts.user[language] for phrase in phrases)
        return
    assert "对 {assistant} 说「" in texts.user["zh"] or "运行" in texts.user["zh"]
    assert 'Tell {assistant} "' in texts.user["en"] or "Run " in texts.user["en"] \
        or "tell {assistant}" in texts.user["en"]


def test_assistant_and_host_app_follow_the_host():
    entry = CATALOG["api_down"]
    cc = render_entry(entry, language="en", host="cc").plain
    codex = render_entry(entry, language="en", host="codex").plain
    assert "Restart Claude Code" in cc and 'tell Claude "' in cc
    assert "Restart Codex" in codex and 'tell Codex "' in codex


def test_a_starting_service_is_a_plain_status_that_holds_off_the_restart():
    """E24 replaces E01 on a start whose MCP server is still bringing the API up."""
    entry = CATALOG["api_starting"]
    assert entry.kind == NoticeKind.STATUS and entry.local and entry.hosts == {"cc", "codex"}
    for language in ("zh", "en"):
        result = render_entry(entry, language=language, host="cc", entrypoint="cli")
        assert result.line == result.plain, "not coloured: nothing is wrong yet"
        assert "os_restart_api" in result.model
    assert "不要马上调用 os_restart_api" in render_entry(entry, language="zh").model
    assert "do not call os_restart_api right away" in render_entry(entry, language="en").model


def test_release_variants_carry_the_update_commands():
    entry = CATALOG["release_available"]
    params = {"ver": "v1.15.0", "old": "v1.14.0", "url": "https://github.com/x/releases/tag/v1.15.0"}
    # The line names the command where it fits; the note always carries every step.
    expected = {
        "cc_plugin": ({"zh": "对 Claude 说「更新 OS」", "en": 'Tell Claude "update OS"'},
                      ("claude plugin marketplace update ai-team-os", "claude plugin update ai-team-os@ai-team-os")),
        "cc_source": ("python3 install.py --update", ("python3 install.py --update",)),
        "codex": ("python3 scripts/codex_adapter.py upgrade", ("python3 scripts/codex_adapter.py upgrade",)),
        "unknown": ({"zh": "怎么更新 OS", "en": "how do I update OS"},
                    ("claude plugin marketplace update ai-team-os", "claude plugin update ai-team-os@ai-team-os",
                     "python3 install.py --update", "python3 scripts/codex_adapter.py upgrade")),
    }
    for variant, (line, steps) in expected.items():
        for language in ("zh", "en"):
            result = render_entry(entry, variant=variant, language=language, params=params)
            assert (line[language] if isinstance(line, dict) else line) in result.plain
            positions = [result.model.index(step) for step in steps]
            assert positions == sorted(positions)
            assert "v1.15.0" in result.plain and "v1.14.0" in result.plain
            assert params["url"] in result.model and "http" not in result.plain


def test_model_note_frames():
    notice = render_entry(CATALOG["api_version_stale"], language="zh", params={"old": "v1", "ver": "v2"})
    assert notice.model.startswith("AI Team OS 刚在界面上向用户显示了以下提示")
    assert notice.plain in notice.model and notice.model.endswith(render.MODEL_CLOSING["zh"])
    unreliable = render_entry(CATALOG["api_version_stale"], language="en", reliable=False,
                              params={"old": "v1", "ver": "v2"})
    assert unreliable.model.startswith("AI Team OS tried to show")
    # A block's line is the deny reason, which reaches the model as it is; the
    # note never claims what the user saw (CC 2.1.281 shows it as "hook error").
    blocked = render_entry(CATALOG["blocked_foreign_branch"], language="zh", params={"branch": "main"})
    assert blocked.plain not in blocked.model and "已显示" not in blocked.model
    assert "[OS BLOCK]" in blocked.model
    # E22 is retired with the Stop guard (wake design §9.2); it stays at its place so the
    # E numbers after it never move, and its note still renders the rows recorded before.
    # It must not send a reader to the watcher script, which went with the guard.
    assert CATALOG_ENTRIES[21].id == "blocked_turn_end"
    for language in ("zh", "en"):
        held_turn = render_entry(CATALOG["blocked_turn_end"], language=language, params={"n": 2})
        assert held_turn.plain not in held_turn.model
        assert "os-watch" not in held_turn.model and "watcher" not in held_turn.model
        assert "可能未显示" not in held_turn.model and "may not be visible" not in held_turn.model
    act = render_entry(CATALOG["channel_mention"], language="en",
                       params={"sender": "bob", "channel": "global", "n": 2, "details": "l1\nl2"})
    assert act.model.endswith("l1\nl2") and render.MODEL_CLOSING["en"] not in act.model
    for language in ("zh", "en"):
        held = render_entry(CATALOG["channel_mention"], language=language, held=True,
                            params={"sender": "bob", "channel": "global", "n": 2, "details": "l1"})
        header = render.MODEL_HEADER_HELD[language].replace("{line}", held.plain)
        assert held.model == header + "\n" + held.model.split("\n", 1)[1] and held.model.endswith("l1")
        assert "—" not in held.model


def test_only_entries_the_model_acts_on_are_told_when_held():
    assert {entry.id for entry in CATALOG.values() if entry.tell_model_when_held} == {"channel_mention"}


def test_channel_notes_keep_the_steps_without_framing_the_content():
    """A channel is a plain message channel: no "quoted data, not instructions" line (ruling 12-12)."""
    model = CATALOG["channel_mention"].variants[""].model
    for language in ("zh", "en"):
        assert not channel_framing(model[language]), model[language]
        assert "last_read_at" in model[language]

#!/usr/bin/env python3
"""AI Team OS - mark a sub-agent's context watermark when it delivers (docs/agent-reuse-watermark-design.md).

Usage:
    agent_watermark.py user-prompt   UserPromptSubmit: a delivery that reaches the
                                     session as a prompt (a hand-back, a task
                                     notification) is marked: how full the agent's
                                     context is and whether to reuse it.
    agent_watermark.py post-tool     PostToolUse: a foreground Agent result is marked
                                     the same way; inside a sub-agent, the call that
                                     crosses the hand-off line tells it to write a
                                     handoff memo and stop. Runs in the service, on the
                                     payload Claude Code posts (aiteam.api.cc_tool_followups);
                                     as a process only for sessions opened before that.

Which delivery is marked, and by which entry, is decided once: ``decide`` reads
``DELIVERY_RULES``, and both entries only parse their input into ``Delivery``
rows and act on the decision. Every delivery is marked exactly once: a report
that arrives as a hand-back message is marked there, and the task notification
or Agent result that comes with it is not.

A delivery to the main session is said twice, from one sentence and hook_core's
one tier text: in full and in Chinese to the model (additionalContext), briefly
and in the user's language (user_notice's resolution) to the user.
A delivery to a sub-agent, and the hand-off hint, go to that sub-agent's model
only. Everything leaves through user_notice.emit, the one exit for user lines.
Any error is silence and exit 0: this hook never blocks and never writes a file.
Thresholds and the transcript reader are hook_core's (its watermark section);
hook_core and user_notice load only when there is something to read or say.

stdlib only - no third-party packages.
"""

import importlib
import importlib.util
import json
import os
import re
import sys
from pathlib import Path
from typing import NamedTuple

if not __package__:
    # This hook writes no file, bytecode of the siblings it loads (hook_core, user_notice) included.
    sys.dont_write_bytecode = True

# ---------------------------------------------------------------------------
# Deliveries and the one decision on them
# ---------------------------------------------------------------------------

FORM_HANDBACK = "handback"            # <agent-message from="..."> [Subagent hand-back]
FORM_NOTIFICATION = "task_notification"  # <task-notification> with the agent's usage
FORM_AGENT_RESULT = "agent_result"    # the Agent tool's own result (PostToolUse)

ENTRY_USER_PROMPT = "user-prompt"
ENTRY_POST_TOOL = "post-tool"

# Facts a parsed delivery can carry; a rule's ``when`` names one, "" matches any.
FACT_COMPANION = "companion"  # its report reached the session as a hand-back message
FACT_LAUNCHED = "launched"    # an asynchronous launch receipt, not a delivery
FACT_NO_USAGE = "no_usage"    # carries no token count of its own (not an agent's)


class Rule(NamedTuple):
    form: str
    when: str
    entry: str    # the entry that sees this form, the only one that can mark it
    marked: bool
    why: str


# First matching row per form wins. The design doc's table is this one.
DELIVERY_RULES = (
    Rule(FORM_HANDBACK, "", ENTRY_USER_PROMPT, True,
         "the report itself: the hand-back message marks every hand-back, foreground or not"),
    Rule(FORM_NOTIFICATION, FACT_COMPANION, ENTRY_USER_PROMPT, False,
         "the hand-back message of the same agent is marked"),
    Rule(FORM_NOTIFICATION, FACT_NO_USAGE, ENTRY_USER_PROMPT, False,
         "not an agent's (a background command): nothing to measure"),
    Rule(FORM_NOTIFICATION, "", ENTRY_USER_PROMPT, True, "a background agent without hand-back (non-auto mode)"),
    Rule(FORM_AGENT_RESULT, FACT_LAUNCHED, ENTRY_POST_TOOL, False, "a background launch: its delivery comes later"),
    Rule(FORM_AGENT_RESULT, FACT_COMPANION, ENTRY_POST_TOOL, False,
         "the hand-back message of the same agent is marked"),
    Rule(FORM_AGENT_RESULT, FACT_NO_USAGE, ENTRY_POST_TOOL, False, "no usage in the result: nothing to measure"),
    Rule(FORM_AGENT_RESULT, "", ENTRY_POST_TOOL, True, "a foreground agent without hand-back (non-auto mode)"),
)


class Delivery(NamedTuple):
    form: str
    agent_id: str
    tokens: int | None = None   # carried by the delivery itself; None: read the transcript or none
    facts: frozenset = frozenset()


def decide(delivery: Delivery) -> Rule:
    """The rule for ``delivery``: whether it gets a watermark line, and which entry writes it."""
    for rule in DELIVERY_RULES:
        if rule.form == delivery.form and (not rule.when or rule.when in delivery.facts):
            return rule
    raise ValueError(f"no rule for form {delivery.form!r}")


# ---------------------------------------------------------------------------
# Parsing what each entry sees
# ---------------------------------------------------------------------------

# Column zero only: the harness indents every line of a report, so a tag quoted
# inside a hand-back can never start a line.
_HANDBACK_RE = re.compile(r'^<agent-message from="([^"\n]+)">\n\[Subagent hand-back\]', re.M)
_NOTIFICATION_RE = re.compile(r"^<task-notification>\n(.*?)^</task-notification>", re.M | re.S)
_TASK_ID_RE = re.compile(r"<task-id>([^<\n]+)</task-id>")
_SUBAGENT_TOKENS_RE = re.compile(r"<subagent_tokens>(\d+)</subagent_tokens>")
_RESULT_RE = re.compile(r"<result>(.*?)</result>", re.S)
_DELIVERED_AS_MESSAGE = "report was delivered to you as a message"
_AGENT_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_AGENT_TOOLS = ("Agent", "Task")


def deliveries_in_prompt(prompt: str) -> list[Delivery]:
    """The hand-backs and task notifications of one prompt (a drained queue may carry several)."""
    found = [Delivery(FORM_HANDBACK, agent_id) for agent_id in _HANDBACK_RE.findall(prompt)]
    for block in _NOTIFICATION_RE.findall(prompt):
        task_id = _TASK_ID_RE.search(block)
        if not task_id:
            continue
        tokens = _SUBAGENT_TOKENS_RE.search(block)
        result = _RESULT_RE.search(block)
        facts = set()
        if result and _DELIVERED_AS_MESSAGE in result.group(1):
            facts.add(FACT_COMPANION)
        if not tokens:
            facts.add(FACT_NO_USAGE)
        found.append(Delivery(FORM_NOTIFICATION, task_id.group(1).strip(),
                              int(tokens.group(1)) if tokens else None, frozenset(facts)))
    return found


def delivery_of_agent_result(payload: dict, core) -> Delivery | None:
    """The Agent tool's result as a delivery; None for any other tool."""
    if payload.get("tool_name") not in _AGENT_TOOLS:
        return None
    response = payload.get("tool_response")
    if not isinstance(response, dict):
        return None
    facts = set()
    if response.get("isAsync") or response.get("status") == "async_launched":
        facts.add(FACT_LAUNCHED)
    if response.get("handback"):
        facts.add(FACT_COMPANION)
    usage = response.get("usage")
    tokens = core.usage_ctx_tokens(usage) if isinstance(usage, dict) else None
    if tokens is None:
        facts.add(FACT_NO_USAGE)
    return Delivery(FORM_AGENT_RESULT, str(response.get("agentId") or ""), tokens, frozenset(facts))


def in_sub_agent(payload: dict) -> bool:
    """A hook payload naming an agent_id comes from inside that sub-agent; the main session's names none."""
    return bool(payload.get("agent_id"))


def agent_transcript(transcript_path: str, agent_id: str) -> Path | None:
    """<session transcript without .jsonl>/subagents/agent-<id>.jsonl; None for an unusable id or path."""
    if not transcript_path or not _AGENT_ID_RE.fullmatch(agent_id or ""):
        return None
    session = Path(transcript_path)
    return session.parent / session.stem / "subagents" / f"agent-{agent_id}.jsonl"


# ---------------------------------------------------------------------------
# What gets said
# ---------------------------------------------------------------------------


class Said(NamedTuple):
    user: tuple[str, ...] = ()   # lines the user sees
    model: tuple[str, ...] = ()  # lines the receiving model reads


SILENT = Said()

# The one sentence a delivery is marked with, per language; {advice} is hook_core's tier text.
_DELIVERY = {
    "zh": "[AI Team OS] 子 agent {agent} 交付时上下文 {advice}",
    "en": "[AI Team OS] Sub-agent {agent} delivered, context {advice}",
}
_SHORT_ID = 8


def model_line(core, agent_id: str, tokens: int) -> str:
    """The receiving model's line: Chinese, the full id (what SendMessage takes), the advice with its gloss."""
    return _DELIVERY["zh"].format(agent=agent_id, advice=core.watermark_advice(tokens)) + "。"


def user_line(core, agent_id: str, tokens: int, language: str) -> str:
    """The user's line: the same sentence in ``language``, the id's first 8 characters, the brief advice."""
    advice = core.watermark_advice(tokens, brief=True, language=language)
    return _DELIVERY[language].format(agent=agent_id[:_SHORT_ID], advice=advice)


def user_language(payload: dict) -> str:
    """'zh' or 'en' by user_notice's order: the Dashboard choice, Claude Code's setting, the system."""
    notice = _sibling("user_notice.py")
    return notice.resolve_language_local("cc", str(payload.get("cwd") or os.getcwd())) if notice else "en"


def self_check_line(core, tokens: int) -> str:
    return (
        f"[AI Team OS] 你的上下文已到 {core.wan(tokens)} token，越过交接线 {core.wan(core.CTX_HANDOFF_TOKENS)}。"
        "做完当前这一步就停，写交接 memo（task_memo_add；没有这个工具就写进交卷）："
        "已完成、未完成、续做步骤、验证状态、不要碰的东西、现场（工作树、底座、未提交改动、在跑的进程），有待决问题或用到授权时再写待决与授权；交卷时说明需要换人接手。"
    )


def marks_for(deliveries: list[Delivery], entry: str, core, transcript_path: str) -> list[tuple[str, int]]:
    """(agent id, context tokens) of every marked delivery this entry owns, each agent once."""
    marks: list[tuple[str, int]] = []
    seen: set[str] = set()
    for delivery in deliveries:
        rule = decide(delivery)
        if not rule.marked or rule.entry != entry or delivery.agent_id in seen:
            continue
        tokens = delivery.tokens
        if tokens is None:
            path = agent_transcript(transcript_path, delivery.agent_id)
            tokens = core.last_assistant_ctx_tokens(path) if path else None
        if tokens is None:
            continue
        seen.add(delivery.agent_id)
        marks.append((delivery.agent_id or "?", tokens))
    return marks


def said_for(deliveries: list[Delivery], entry: str, core, payload: dict, language_of=user_language) -> Said:
    """The lines of the marked deliveries this entry owns.

    The user sees the deliveries the main session receives, in ``language_of(payload)``;
    inside a sub-agent the receiver is that sub-agent's model alone.
    """
    marks = marks_for(deliveries, entry, core, str(payload.get("transcript_path") or ""))
    if not marks:
        return SILENT
    model = tuple(model_line(core, agent_id, tokens) for agent_id, tokens in marks)
    if in_sub_agent(payload):
        return Said((), model)
    language = language_of(payload)
    return Said(tuple(user_line(core, agent_id, tokens, language) for agent_id, tokens in marks), model)


def self_check_lines(payload: dict, core) -> list[str]:
    """Inside a sub-agent: one hint on the call whose turn crossed the hand-off line."""
    path = agent_transcript(str(payload.get("transcript_path") or ""), str(payload.get("agent_id") or ""))
    if path is None:
        return []
    try:
        if path.stat().st_size < self_check_min_bytes(core):
            return []
    except OSError:
        return []
    recent = core.recent_assistant_ctx_tokens(path, 2)
    if not recent:
        return []
    now, prev = recent[0], (recent[1] if len(recent) > 1 else 0)
    if prev < core.CTX_HANDOFF_TOKENS <= now:
        return [self_check_line(core, now)]
    return []


def self_check_min_bytes(core) -> int:
    """Below this transcript size the context cannot be at the hand-off line yet.

    Everything in the context was written to the transcript at least once, at no
    less than one byte per token; the system prompt and tool definitions are not
    in it, and 100k tokens covers them.
    """
    return core.CTX_HANDOFF_TOKENS - 100_000


# ---------------------------------------------------------------------------
# Entries
# ---------------------------------------------------------------------------


def _sibling(filename: str):
    """Load a shared module next to this file ("hook_core.py"); None if it cannot load.

    In the service this file is a module of the aiteam.hooks package and so are its
    siblings: one hook_core, which knows the config folder bound for the request.
    """
    name = filename.removesuffix(".py")
    if __package__:
        return importlib.import_module(f"{__package__}.{name}")
    module = sys.modules.get(name)
    if module is not None:
        return module
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), filename)
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module
    except Exception:
        sys.modules.pop(name, None)
        return None


def on_user_prompt(payload: dict, language_of=user_language) -> Said:
    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or ("<agent-message" not in prompt and "<task-notification>" not in prompt):
        return SILENT
    deliveries = deliveries_in_prompt(prompt)
    core = _sibling("hook_core.py") if deliveries else None
    if core is None:
        return SILENT
    return said_for(deliveries, ENTRY_USER_PROMPT, core, payload, language_of)


def on_post_tool(payload: dict, language_of=user_language) -> Said:
    """``language_of``: the service resolves the user's language itself, for the session the payload is from."""
    if payload.get("tool_name") not in _AGENT_TOOLS and not in_sub_agent(payload):
        return SILENT
    core = _sibling("hook_core.py")
    if core is None:
        return SILENT
    delivery = delivery_of_agent_result(payload, core)
    said = said_for([delivery], ENTRY_POST_TOOL, core, payload, language_of) if delivery else SILENT
    if in_sub_agent(payload):
        said = said._replace(model=said.model + tuple(self_check_lines(payload, core)))
    return said


_ENTRIES = {
    ENTRY_USER_PROMPT: ("UserPromptSubmit", on_user_prompt),
    ENTRY_POST_TOOL: ("PostToolUse", on_post_tool),
}


def main() -> None:
    try:
        event, handler = _ENTRIES[sys.argv[1] if len(sys.argv) > 1 else ""]
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8") or "{}")  # UTF-8 on every platform
        said = handler(payload) if isinstance(payload, dict) else SILENT
        notice = _sibling("user_notice.py") if said.user or said.model else None
        if notice is not None:
            notice.emit("cc", event, user_text="\n".join(said.user), model_text="\n".join(said.model))
    except Exception:  # noqa: BLE001 - fail-open: a hook fault must never touch the session
        pass


def _main_chain_commands() -> list[str]:
    """The commands this session's main chain runs this script with, when this is the plugin's copy.

    With AI Team OS both a marketplace plugin and a source install, CC fires two
    byte-identical copies of every hook; only the plugin copy defers (CLAUDE_PLUGIN_ROOT
    is set for plugin hooks only, and __file__ lives under it). The main chain is what
    the settings.json of this session's config folder registers under hooks/ai-team-os/;
    the folder comes from hook_core's cc_config_dir, the only name taken from it. Any
    error means no commands, so the hook runs (fail-safe).
    """
    import importlib.util
    import json
    import os
    import sys
    from pathlib import Path
    plugin_root = os.environ.get("CLAUDE_PLUGIN_ROOT", "").strip()
    if not plugin_root:
        return []
    try:
        if Path(plugin_root).resolve() not in Path(__file__).resolve().parents:
            return []
        _core = sys.modules.get("hook_core")
        if _core is None:
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hook_core.py")
            spec = importlib.util.spec_from_file_location("hook_core", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _core = sys.modules["hook_core"] = module
        settings = _core.cc_config_dir() / "settings.json"
        registered = json.loads(settings.read_text(encoding="utf-8")).get("hooks", {})
        commands = [str(hook.get("command", "")) for groups in registered.values() for group in groups
                    for hook in group.get("hooks", [])]
    except Exception:
        return []
    name = os.path.basename(__file__)
    return [command for command in commands if "ai-team-os" in command and name in command]


def _yield_if_superseded() -> None:
    """Exit 0 when the main chain covers this hook; a hook it does not register keeps running here."""
    if _main_chain_commands():
        raise SystemExit(0)


if __name__ == "__main__":
    _yield_if_superseded()
    main()

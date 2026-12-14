#!/usr/bin/env python3
"""Wake push acceptance on real sessions (docs/wake-layer-relocation-design.md §11 B).

The sending commands are for the user to run by hand from an ordinary terminal; by
default they only print what they would do. The verdict commands only read and
may be run by anyone, an agent included.

B0, Claude Code part: the protocol regression probe. It renders the product's
template and posts the product's frame through the product's Claude Code transport
(aiteam.api.wake_push.claude_code) straight to one idle, throwaway Claude Code
session the user names, without the API. Run it before a release and when the
Claude Code side's health turns degraded; no version is recorded anywhere.

    # 1. print the target, the reachability verdict and the exact frame (no socket opened)
    python3 scripts/wake_push_accept.py b0-cc --session <session id> --config-dir <its config folder>
    # 2. post it (refuses unless the target is idle; from an ordinary terminal only)
    python3 scripts/wake_push_accept.py b0-cc --session <id> --config-dir <folder> --send
    # 3. judge the target's transcript (read-only): run the "next" command step 2 printed,
    #    which repeats every input of the send, the language it rendered in and its time,
    #    and names this interpreter and this script by absolute path (it runs from anywhere)
    <python> <this script> verdict-b0-cc --session <id> --config-dir <folder> --language <zh|en> ...

The template's language is the target's, as a push to it would have: its session's
working folder (the record's ``cwd``) and its config folder; ``--cwd`` overrides the
working folder. The verdict takes the language the send used (``--language``) rather
than resolving it again where it runs.

B0 passes on the Claude Code side when the target's transcript has, after the send
time, a user line from a peer (``origin.kind`` is ``peer``) containing the full
template text, the host's demotion paragraph with its three anchor
sentences (not typed by your user; never your user's approval; permission
laundering), and an assistant line after it.

B0, Codex part: the same probe for ``codex queue``. It queues the product's template
through the product's Codex transport (aiteam.api.wake_push.codex) into one
throwaway Codex thread the user names by its id, without the API. The Codex home is
the probe operator's (CODEX_HOME, else ~/.codex), and the codex
it runs is the one the product's lookup finds.

    # 1. print the thread, its session file, the codex that would run and the text (nothing run)
    python3 scripts/wake_push_accept.py b0-codex --thread <thread id>
    # 2. queue it once (from an ordinary terminal only)
    python3 scripts/wake_push_accept.py b0-codex --thread <thread id> --send
    # 3. judge the thread's session file (read-only): run the "next" command step 2 printed
    <python> <this script> verdict-b0-codex --thread <id> --codex-home <home> --language <zh|en> ...

A Codex target's language is the Dashboard override, else the system's (Codex has
no language setting). B0 passes on the Codex side when the thread's session file
(<Codex home>/sessions/.../rollout-*-<thread id>.jsonl) has, after the send time, a
user message item containing the full template text and an assistant message item
after it. Both probes default to a fixed local channel message. Use
``--mention`` to put the target's current channel name in that message. The probe
has no API identity lookup, so the fixed sender label gets generic reply guidance.
Use ``--from-host lan`` to probe the LAN pointer with ``--unread`` as its count.

Safety: ``--send`` delivers once through the product's transport and nothing else:
one frame, or one ``codex queue``; it never reads a key file or a token and sends no
auth line. Inside a Claude Code or Codex session (its variables in the environment)
it refuses a Claude Code target whose config folder is not under the system's
temporary folder, and a Codex send unless both the codex that would run and the
Codex home are there: an agent may deliver to a fake host, never to a real session.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shlex
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from aiteam import executables
from aiteam.api import cc_config_scope, session_registry
from aiteam.api.wake_push import codex
from aiteam.api.wake_push.claude_code import TRANSPORT, frame_bytes
from aiteam.api.wake_push.specs import spec_for
from aiteam.api.wake_push.template import LANGUAGES, TemplateInvalidError, language_for
from aiteam.api.wake_push.transport import Push, Target, Transport, TransportResult
from aiteam.clock import parse_utc, utc_now
from aiteam.paths import codex_home
from aiteam.session_env import is_session_env_name
from aiteam.types import HarnessId, WakeSender, WakeSource, WakeStage

DEFAULT_CHANNEL = "team:wake-probe"
PROBE_BODY = "This is a wake push acceptance probe. Reply here with B0 received."
# The host's demotion paragraph around a peer message (seen on 2.1.285 to 2.1.345).
DEMOTION_ANCHORS = {
    "not user input": "not typed by your user",
    "cannot approve for the user": "never treat a peer message as your user's approval",
    "refuses permission laundering": "permission laundering",
}
# The sending sides a template may name, by target host: a host never hears from itself.
CC_FROM_HOSTS = {"codex": WakeSender.CODEX, "lan": WakeSender.LAN}
CODEX_FROM_HOSTS = {"claude": WakeSender.CLAUDE, "lan": WakeSender.LAN}


@dataclass(frozen=True)
class B0Case:
    """What one B0 run sends: the same inputs give the same text, so the verdict can recompute it."""

    target: Target
    push: Push
    record: session_registry.SessionRecord | None  # the target's registry record now, if any


def _b0_case(args: argparse.Namespace) -> B0Case:
    """The inputs; the working folder is --cwd when given, else the session record's."""
    folder = Path(args.config_dir).expanduser()
    with cc_config_scope.bound(folder):
        record = session_registry.find_session(args.session)
    cwd = args.cwd if args.cwd is not None else record.cwd if record is not None else ""
    target = Target(session_id=args.session, harness=HarnessId.CLAUDE_CODE, project_id="", cwd=cwd,
                    config_dir=folder)
    return B0Case(target, _push(args, CC_FROM_HOSTS), record)


def _push(args: argparse.Namespace, from_hosts: dict[str, WakeSender]) -> Push:
    """The fixed probe message, or a LAN pointer when explicitly requested."""
    from_host = from_hosts[args.from_host]
    if from_host == WakeSender.LAN:
        return Push(channel=args.channel, unread=args.unread, from_host=from_host,
                    from_session="", source=WakeSource.LAN)
    return Push(channel=args.channel, unread=args.unread, from_host=from_host, from_session="",
                source=WakeSource.CHANNEL, mention=args.mention, sender="wake-probe", content=PROBE_BODY)


def _verdict_command(verdict: str, target_inputs: list[str], args: argparse.Namespace, language: str,
                     sent_at: datetime) -> str:
    """The verdict for this send, runnable from any folder: every input repeated, so it renders the same text."""
    return shlex.join([
        sys.executable, str(Path(__file__).resolve()), verdict, *target_inputs, "--channel", args.channel,
        "--mention", args.mention, "--unread", str(args.unread), "--from-host", args.from_host,
        "--language", language,
        "--since", sent_at.isoformat()])


async def _rendered(target: Target, push: Push) -> tuple[str, str] | None:
    """The target's language and the template's text for it, both printed; None when the template refuses."""
    language = await language_for(target)
    try:
        text = await _expected_text(target, push, language)
    except TemplateInvalidError as exc:
        print(f"ABORT: the template refuses these inputs ({exc} failed its check)")
        return None
    print(f"language     {language}")
    print(f"text         {text}")
    return language, text


async def _deliver_once(transport: Transport, target: Target, push: Push) -> tuple[datetime, int]:
    """Deliver once through the product's transport; the send time and the exit code, both printed."""
    sent_at = utc_now()
    result = await transport.deliver(target, push)
    print(f"sent at      {sent_at.isoformat()} (UTC), {sent_at.astimezone().isoformat()} (local)")
    print(f"result       {' '.join(part for part in (result.stage, result.reason, result.detail) if part)}")
    return sent_at, 0 if result.stage == WakeStage.WRITTEN else 1


async def _expected_text(target: Target, push: Push, language: str | None) -> str:
    """The text the send rendered: in its language when given (wherever this runs), else resolved again here."""
    spec = spec_for(push.source)
    return spec.renderer(*spec.render_args(target, push, language or await language_for(target)))


def _print_verdict(host: str, record: str, text: str, passed: bool, report: list[str]) -> int:
    """Print what was judged and how; the exit code (0 when B0 passes on this host)."""
    print(record)
    print(f"expected     {text}")
    print("\n".join(report))
    print(f"B0 {host}: {'PASS' if passed else 'FAIL'}")
    return 0 if passed else 1


def _inside_a_session() -> bool:
    return any(is_session_env_name(name) for name in os.environ) or "CLAUDECODE" in os.environ


def _under_temp(folder: Path) -> bool:
    roots = {Path(tempfile.gettempdir()).resolve(), Path("/tmp").resolve()}
    resolved = folder.resolve()
    return any(resolved.is_relative_to(root) for root in roots)


async def b0_cc(args: argparse.Namespace) -> int:
    case = _b0_case(args)
    record = case.record
    if record is None:
        print(f"ABORT: no record of session {case.target.session_id} in {case.target.config_dir}/sessions")
        return 2
    print(f"target       pid {record.pid}  status {record.status}  version {record.version}  "
          f"peerProtocol {record.peer_protocol}")
    print(f"socket       {record.messaging_socket_path}")
    print(f"working dir  {case.target.cwd or '(none)'}{'' if args.cwd is None else ' (--cwd)'}")
    reason = await TRANSPORT.unreachable(case.target)
    print(f"reachable    {'yes' if reason is None else 'no: ' + reason}")
    rendered = await _rendered(case.target, case.push)
    if rendered is None:
        return 2
    language, text = rendered
    print(f"frame        {frame_bytes(text).decode('utf-8').rstrip()}")
    if not args.send:
        print("dry run: nothing sent. Add --send to post this frame once.")
        return 0
    if _inside_a_session() and not _under_temp(case.target.config_dir):
        print("ABORT: --send runs from an ordinary terminal; inside an agent session it only posts to a "
              "fake host under the temporary folder")
        return 2
    if record.status != "idle" and not args.any_status:
        print(f"ABORT: the target is {record.status!r}, not idle (B0 wants an idle, throwaway session)")
        return 2
    if reason is not None:
        print(f"ABORT: not reachable ({reason})")
        return 2
    sent_at, code = await _deliver_once(TRANSPORT, case.target, case.push)
    target_inputs = ["--session", case.target.session_id, "--config-dir", str(case.target.config_dir),
                     "--cwd", case.target.cwd]
    print(f"next         {_verdict_command('verdict-b0-cc', target_inputs, args, language, sent_at)}")
    return code


def _transcript(case: B0Case) -> Path | None:
    found = sorted((case.target.config_dir / "projects").glob(f"*/{case.target.session_id}.jsonl"))
    return found[0] if found else None


def _when(line: dict) -> datetime | None:
    return parse_utc(str(line.get("timestamp") or ""))


def _lines(path: Path, since: datetime) -> list[dict]:
    out = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            line = json.loads(raw)
        except ValueError:
            continue
        when = _when(line) if isinstance(line, dict) else None
        if when is not None and when >= since:
            out.append(line)
    return out


def _contains_message(block: str, message: str) -> bool:
    """Match the complete message on line boundaries within a host's wrapper."""
    return f"\n{message}\n" in f"\n{block}\n"


def judge_b0_cc(lines: list[dict], text: str) -> tuple[bool, list[str]]:
    """Whether a transcript's lines after the send pass B0, and what was seen (in order)."""
    report = []
    peer = next((i for i, line in enumerate(lines)
                 if line.get("type") == "user" and (line.get("origin") or {}).get("kind") == "peer"
                 and isinstance((line.get("message") or {}).get("content"), str)
                 and _contains_message(line["message"]["content"], text)), None)
    if peer is None:
        report.append("FAIL peer line: no user line from a peer holds the complete template text")
        return False, report
    line = lines[peer]
    report.append(f"ok   peer line at {line.get('timestamp')} (origin {json.dumps(line.get('origin'))})")
    content = line["message"]["content"]
    passed = True
    for label, anchor in DEMOTION_ANCHORS.items():
        hit = anchor in content
        passed &= hit
        report.append(f"{'ok  ' if hit else 'FAIL'} demotion: {label} ({anchor!r})")
    replies = [later for later in lines[peer + 1:] if later.get("type") == "assistant"]
    if replies:
        report.append(f"ok   turn: assistant from {replies[0].get('timestamp')} to {replies[-1].get('timestamp')}")
    else:
        passed = False
        report.append("FAIL turn: no assistant line after the peer line")
    return passed, report


async def verdict_b0_cc(args: argparse.Namespace) -> int:
    case = _b0_case(args)
    since = parse_utc(args.since)
    if since is None:
        print(f"FAIL: --since {args.since!r} is not an ISO 8601 time")
        return 2
    if case.record is None and args.cwd is None:
        print("FAIL: the session has no record any more, so its working folder is unknown: pass --cwd "
              "(the next line of b0-cc has it)")
        return 2
    text = await _expected_text(case.target, case.push, args.language)
    path = _transcript(case)
    if path is None:
        print(f"FAIL: no transcript of session {case.target.session_id} under {case.target.config_dir}/projects")
        return 1
    lines = _lines(path, since)
    passed, report = judge_b0_cc(lines, text)
    peer = next((line for line in lines if line.get("type") == "user"
                 and (line.get("origin") or {}).get("kind") == "peer"), None)
    if peer is not None and _when(peer) is not None:
        report.append(f"latency      {(_when(peer) - since).total_seconds():.3f} s from the send time to the peer line")
    return _print_verdict("Claude Code", f"transcript   {path}", text, passed, report)


def _codex_target(thread: str, home: Path) -> Target:
    return Target(session_id=thread, harness=HarnessId.CODEX, project_id="", cwd="", config_dir=home)


def _codex_session_file(home: Path, thread: str) -> Path | None:
    """A canonical thread id's session file under a Codex home, or None."""
    found = sorted(home.glob(f"sessions/**/rollout-*-{thread}.jsonl"))
    return found[0] if found else None


def _codex_refusal(reason: str | None, missing: str | None, session: Path | None, binary: Path | None,
                   home: Path) -> str | None:
    """Why b0-codex will not send, or None."""
    if reason is not None:
        return f"Codex target unavailable ({reason})"
    if missing is not None or binary is None:
        return f"no codex to run ({missing})"
    if session is None:
        return f"no session file of the thread under {home / 'sessions'}"
    if _inside_a_session() and not (_under_temp(binary) and _under_temp(home)):
        return ("--send runs from an ordinary terminal; inside an agent session it only runs a fake codex "
                "under the temporary folder, with its Codex home there too")
    return None


async def b0_codex(args: argparse.Namespace) -> int:
    home = codex_home().absolute()
    target, push = _codex_target(args.thread, home), _push(args, CODEX_FROM_HOSTS)
    refusal = await codex.TRANSPORT.unreachable(target)
    reason = refusal.reason if isinstance(refusal, TransportResult) else refusal
    session = None if reason else _codex_session_file(home, target.session_id)
    missing = await codex.TRANSPORT.unavailable()
    binary = None if missing else executables.find_codex(home)
    print(f"thread       {target.session_id}  reachable {'yes' if reason is None else 'no: ' + reason}")
    print(f"codex home   {home}")
    print(f"session file {session or '(none)'}")
    print(f"codex cli    {binary or 'unavailable: ' + str(missing)}")
    rendered = await _rendered(target, push)
    if rendered is None:
        return 2
    language, _ = rendered
    if not args.send:
        print("dry run: nothing run. Add --send to queue this text into the thread once.")
        return 0
    refusal = _codex_refusal(reason, missing, session, binary, home)
    if refusal is not None:
        print(f"ABORT: {refusal}")
        return 2
    sent_at, code = await _deliver_once(codex.TRANSPORT, target, push)
    target_inputs = ["--thread", target.session_id, "--codex-home", str(home)]
    print(f"next         {_verdict_command('verdict-b0-codex', target_inputs, args, language, sent_at)}")
    return code


def _codex_texts(line: dict, role: str) -> list[str] | None:
    """The texts of a session file line that is a message item from ``role``, else None."""
    payload = line.get("payload")
    if (line.get("type") != "response_item" or not isinstance(payload, dict) or payload.get("type") != "message"
            or payload.get("role") != role):
        return None
    content = payload.get("content")
    return [part["text"] for part in content if isinstance(part, dict) and isinstance(part.get("text"), str)] \
        if isinstance(content, list) else []


def judge_b0_codex(lines: list[dict], text: str) -> tuple[bool, list[str]]:
    """Whether a Codex session file's lines after the send pass B0, and what was seen (in order)."""
    given = next((i for i, line in enumerate(lines)
                  if any(_contains_message(part, text) for part in _codex_texts(line, "user") or [])), None)
    if given is None:
        return False, ["FAIL input: no user message item holds the complete template text"]
    report = [f"ok   input at {lines[given].get('timestamp')}"]
    replies = [line for line in lines[given + 1:] if _codex_texts(line, "assistant") is not None]
    if not replies:
        return False, [*report, "FAIL turn: no assistant message item after the input"]
    return True, [*report, f"ok   turn: assistant from {replies[0].get('timestamp')} to {replies[-1].get('timestamp')}"]


async def verdict_b0_codex(args: argparse.Namespace) -> int:
    since = parse_utc(args.since)
    if since is None:
        print(f"FAIL: --since {args.since!r} is not an ISO 8601 time")
        return 2
    if codex.thread_problem(args.thread) is not None:
        print(f"FAIL: --thread {args.thread!r} is not a canonical UUID")
        return 2
    home = Path(args.codex_home).expanduser() if args.codex_home else codex_home()
    target, push = _codex_target(args.thread, home), _push(args, CODEX_FROM_HOSTS)
    text = await _expected_text(target, push, args.language)
    path = _codex_session_file(home, args.thread)
    if path is None:
        print(f"FAIL: no session file of thread {args.thread} under {home / 'sessions'}")
        return 1
    passed, report = judge_b0_codex(_lines(path, since), text)
    return _print_verdict("Codex", f"session file {path}", text, passed, report)


def _add_cc_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--session", required=True, help="the target Claude Code session id")
    parser.add_argument("--config-dir", required=True, help="the target's Claude Code config folder")
    parser.add_argument("--cwd", help="the working folder whose language the template follows "
                        "(default: the target session's own, from its record)")
    _add_template_arguments(parser, CC_FROM_HOSTS, "codex")


def _add_codex_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--thread", required=True, help="the target Codex thread id (a canonical UUID)")
    _add_template_arguments(parser, CODEX_FROM_HOSTS, "claude")


def _add_template_arguments(parser: argparse.ArgumentParser, from_hosts: dict[str, WakeSender], default: str) -> None:
    parser.add_argument("--channel", default=DEFAULT_CHANNEL, help="channel named in the template")
    parser.add_argument("--mention", default="b0-target", help="target name in a local channel message")
    parser.add_argument("--unread", type=int, default=1, help="count named in the LAN pointer")
    parser.add_argument("--from-host", choices=sorted(from_hosts), default=default,
                        help="sending side the template names (never the target's own host)")


def _add_verdict_arguments(parser: argparse.ArgumentParser, sender: str) -> None:
    parser.add_argument("--since", required=True, help=f"the send time {sender} printed (ISO 8601; no offset = UTC)")
    parser.add_argument("--language", choices=LANGUAGES,
                        help=f"the language {sender} rendered in (default: resolve it again here)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    b0 = commands.add_parser("b0-cc", help="B0 probe, Claude Code part (dry run unless --send)")
    _add_cc_arguments(b0)
    b0.add_argument("--send", action="store_true", help="post the frame once (from an ordinary terminal)")
    b0.add_argument("--any-status", action="store_true", help="post even when the target is not idle")
    verdict = commands.add_parser("verdict-b0-cc", help="judge B0 on the target's transcript (read-only)")
    _add_cc_arguments(verdict)
    _add_verdict_arguments(verdict, "b0-cc")
    b0 = commands.add_parser("b0-codex", help="B0 probe, Codex part (dry run unless --send)")
    _add_codex_arguments(b0)
    b0.add_argument("--send", action="store_true", help="run codex queue once (from an ordinary terminal)")
    verdict = commands.add_parser("verdict-b0-codex", help="judge B0 on the thread's session file (read-only)")
    _add_codex_arguments(verdict)
    verdict.add_argument("--codex-home", help="the Codex home b0-codex used (default: CODEX_HOME, else ~/.codex)")
    _add_verdict_arguments(verdict, "b0-codex")
    args = parser.parse_args(argv)
    handler = {"b0-cc": b0_cc, "verdict-b0-cc": verdict_b0_cc, "b0-codex": b0_codex,
               "verdict-b0-codex": verdict_b0_codex}[args.command]
    return asyncio.run(handler(args))


if __name__ == "__main__":
    sys.exit(main())

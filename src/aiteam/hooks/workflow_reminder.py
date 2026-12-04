#!/usr/bin/env python3
"""Workflow reminder - PreToolUse guard + reminder hook.

Everything here is about the call that is about to run, so it runs on
PreToolUse only. A PostToolUse invocation exits at once, silently: running the
same checks again after the tool injected every advisory a second time and
reported a "block" for a command that had already run.

Two phases, in this order:
  1. Local guards (S3-S6 may exit(2); S1 only warns): pure Python plus read-only git.
     They run before any HTTP, so a stalled OS API can never push a blocking
     verdict past Claude Code's 5s hook limit - a killed hook is a silent allow.
  2. Advisory reminders. Only the task-wall check on a named Agent dispatch asks
     the OS API (project resolve cached per cwd for 5 min in supervisor-state.json).
     The first Agent or Workflow call of a context also gets the dispatch hint
     (the rules the session brief no longer carries), claimed through the brief
     record in user_notice.
Prints nothing at all when there is nothing to say.

Every block is a deny whose reason is one user line (user_notice.emit_block):
Claude Code shows it as the block's red line and hands it to the model, with
the full [OS BLOCK] explanation as model-only context. A branch switched under a
session shows one line too. Both are rendered locally, no HTTP.
Usage: python -m aiteam.hooks.workflow_reminder <PreToolUse|PostToolUse>
"""

import contextlib
import json
import os
import sys
import threading
import time

# ── Process deadline ─────────────────────────────────────────────────────────
#
# Claude Code kills a PreToolUse hook at 5s and then runs the tool anyway, so a
# guard that is still probing at 5s has allowed the command without assessing
# it. The deadline bounds the local guard phase (S1, S3-S6) only: its git probes
# are capped by it and S4 blocks once it has passed, so that phase answers within
# 3.5s of process start; the watchdog below answers at 3.75s if it has not. The
# API-backed phase after it is not covered - each request there has only its own
# timeout. When run as a script both count from the process start the system
# records, which is when the host starts counting too: on a saturated machine the
# interpreter alone took up to 3.6s to reach this file (task 8fd94cd7), so a clock
# started at import could run past 5s. main() called in-process counts from its
# own start. Only main() arms the deadline, and disarms it on the way out; direct
# calls (tests, other importers) keep the per-call git timeouts alone.


def _process_age() -> float:
    """Seconds since this process started, from the system's record; 0.0 where it cannot be read."""
    try:
        if sys.platform == "darwin":
            import ctypes
            import struct

            mib = (ctypes.c_int * 4)(1, 14, 1, os.getpid())  # CTL_KERN, KERN_PROC, KERN_PROC_PID
            info = ctypes.create_string_buffer(1024)  # struct kinfo_proc, 648 bytes on 64-bit macOS
            size = ctypes.c_size_t(len(info))
            if ctypes.CDLL(None).sysctl(mib, 4, info, ctypes.byref(size), None, ctypes.c_size_t(0)) != 0:
                return 0.0
            seconds, micros = struct.unpack_from("qi", info, 0)  # kp_proc.p_starttime, a struct timeval
            age = time.time() - (seconds + micros / 1e6)
        elif sys.platform.startswith("linux"):
            with open("/proc/self/stat", encoding="ascii") as f:
                ticks = int(f.read().rsplit(")", 1)[1].split()[19])  # field 22, starttime, after the command name
            with open("/proc/uptime", encoding="ascii") as f:
                age = float(f.read().split()[0]) - ticks / os.sysconf("SC_CLK_TCK")
        else:
            return 0.0
    except Exception:
        return 0.0
    return age if 0.0 <= age < 60.0 else 0.0  # a hook lives seconds: anything else is a clock that moved


_HOOK_T0 = time.monotonic() - _process_age()
_HOOK_BUDGET_S = 3.5
# Test seam: a test sets this to take the machine's load out of a timing case
# (a long budget) or to inject a timeout (a tiny one). Production leaves it unset.
_BUDGET_ENV = "AITEAM_HOOK_BUDGET_S"
_hook_deadline: float | None = None


def _arm_deadline(started_at: float, budget_s: float = _HOOK_BUDGET_S) -> None:
    global _hook_deadline
    _hook_deadline = started_at + budget_s


def _hook_budget() -> float:
    """_HOOK_BUDGET_S, or the test seam's value when it is a positive number of seconds."""
    try:
        budget = float(os.environ.get(_BUDGET_ENV, ""))
    except ValueError:
        return _HOOK_BUDGET_S
    return budget if 0 < budget <= 600 else _HOOK_BUDGET_S


def _disarm_deadline() -> None:
    global _hook_deadline
    _hook_deadline = None


def _deadline_remaining() -> float | None:
    """Seconds left before the process deadline, or None when none is armed."""
    if _hook_deadline is None:
        return None
    return _hook_deadline - time.monotonic()


def _deadline_passed() -> bool:
    remaining = _deadline_remaining()
    return remaining is not None and remaining <= 0


# ── Watchdog ─────────────────────────────────────────────────────────────────
#
# The deadline is looked at between steps, so it cannot cut a step that blocks:
# one directory listing on a hung mount, one read on a stalled disk. Claude Code
# then kills the hook at 5s and runs the tool, unassessed. So the script's first
# statements, before any file is read or anything but the modules above imported,
# arm a watchdog thread and read the tool call. _WATCHDOG_GRACE_S after the
# deadline, if the guard phase has not answered yet, the watchdog answers for the
# guard at work, or for the first guard still due on this call (_guards_due):
# S4 a timeout block, saying the step it was stuck in; S5 its "could not finish"
# advisory (it never blocks on time); otherwise what the phase has gathered. Its
# documents are static text put together in memory - no notice module, no file -
# and written in one piece before os._exit. The grace lets the guards' own checks
# answer first whenever they can, with the fuller message.
#
# Exactly one side writes: claim() is the one atomic choice. The main flow renders
# a block first and claims only to write it, and claims once the guard phase is
# over (the reminders after it have their own timeouts); a main flow that finds
# the watchdog answering waits for its exit, a watchdog that finds the main flow
# writing leaves without a word. A thread runs while the main one sits in a
# system call; it cannot cut C code that holds the GIL (no guard spends long there).
_WATCHDOG_GRACE_S = 0.25
_TIMEOUT_BLOCK_SHORT = ("[OS BLOCK] 拒绝本次 worktree/分支拆除：安全评估超时（卡在：{stage}），已按拦截处理。"
                        "请本人在终端确认后手动操作，不要重放这条被拦的命令。")
_S5_UNFINISHED = ("[安全] 分支所有权检查未能完成，未拦截：{why}。"
                  "请自己确认没有别的会话在这条分支上干活，再决定要不要提交。")


def _write_all(fd: int, data: bytes) -> None:
    """All of `data` to `fd`, however many writes the pipe takes."""
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


class _Watchdog:
    """The answer of the guard at work, written from a thread once the deadline is past (see above)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._claimed = threading.Event()
        self._fired = False
        self.raw = b""  # the tool call as read from stdin
        self.due: tuple | None = None  # the guards this call is for (_guards_due), once the main flow knows
        self.guard = ""  # the guard at work: "S4" or "S5"
        self.done: set = set()  # the guards that have answered
        self.step = ""  # what the guard at work was doing last
        self.said: list[str] = []  # the advisories the guard phase has gathered

    def arm(self, fire_at: float) -> None:
        threading.Thread(target=self._watch, args=(fire_at,), name="hook-watchdog", daemon=True).start()

    def claim(self) -> bool:
        """Take the one right to write; False when the watchdog has it."""
        with self._lock:
            if self._fired:
                return False
            self._claimed.set()
            return True

    def stand_down(self) -> None:
        """The main flow writes from here; if the watchdog is answering, wait for its exit instead."""
        if not self.claim():
            threading.Event().wait()

    @contextlib.contextmanager
    def at_work(self, guard: str):
        """`guard` is at work for the block; it has answered once the block is left."""
        before, self.guard = self.guard, guard
        try:
            yield
        finally:
            self.guard = before
            self.done.add(guard)

    def _watch(self, fire_at: float) -> None:
        if self._claimed.wait(max(0.0, fire_at - time.monotonic())):
            return
        with self._lock:
            if self._claimed.is_set():
                return
            self._fired = True
        out, err, code = b"", b"", 0
        try:
            out, err, code = self._answer()
        except Exception:
            pass
        finally:
            with contextlib.suppress(Exception):
                _write_all(1, out)
                _write_all(2, err)
            os._exit(code)

    def _answer(self) -> tuple[bytes, bytes, int]:
        """(stdout document, stderr text, exit code), from memory alone."""
        due, stage = self.due, self.step
        if due is None:
            try:
                due = _guards_due(self.raw)  # defined below; the main flow has not got this far
            except Exception:  # not defined yet, an import below hangs: the words on the line tell (design §4.0)
                call = _bash_call(_payload(self.raw))
                due, stage = (_named_guards(call[0]) if call else ()), stage or "载入守卫代码"
        stage = stage or "开始评估之前"
        guard = self.guard or next((g for g in due if g not in self.done), "")
        context = {"hookEventName": "PreToolUse"}
        if guard == "S4":
            text = _TIMEOUT_BLOCK_SHORT.format(stage=stage)
            # The deny and the model's text only: the user's line has one exit, user_notice (I22),
            # which the watchdog must not wait on; the host shows the block without it.
            context.update(permissionDecision="deny", additionalContext=text)
            return json.dumps({"hookSpecificOutput": context}, ensure_ascii=False).encode(), text.encode(), 2
        lines = [*self.said, *([_S5_UNFINISHED.format(why=f"评估超时（卡在：{stage}）")] if guard == "S5" else [])]
        if not lines:
            return b"", b"", 0
        context["additionalContext"] = "\n".join(lines)
        return json.dumps({"hookSpecificOutput": context}, ensure_ascii=False).encode(), b"", 0


_WATCHDOG = _Watchdog()


def _note_step(step: str) -> None:
    """What the guard at work is doing, for the watchdog's answer."""
    _WATCHDOG.step = step


def _read_stdin() -> bytes:
    try:
        return sys.stdin.buffer.read()
    except Exception:
        return b""


# The tool call as the watchdog reads it before anything below the imports exists: plain string work on the
# modules above alone, so an import that hangs leaves it able to answer (design §4.0).
def _payload(raw: bytes) -> dict | None:
    """The tool call from the hook's stdin, its event name filled in from argv when the host left it out."""
    try:
        text = raw.decode("utf-8")
        payload = json.loads(text) if text.strip() else None
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    # CC hook payload doesn't include event type name; inject via CLI arg
    if len(sys.argv) > 1 and "hook_event_name" not in payload:
        payload["hook_event_name"] = sys.argv[1]
    return payload


def _bash_call(payload: dict | None) -> tuple[str, str] | None:
    """(command line, directory) of a PreToolUse Bash call; None for any other tool call."""
    if not payload or payload.get("hook_event_name") != "PreToolUse" or payload.get("tool_name") != "Bash":
        return None
    tool_input = payload.get("tool_input")
    cmd = tool_input.get("command") if isinstance(tool_input, dict) else None
    return (cmd, payload.get("cwd") or os.getcwd()) if isinstance(cmd, str) else None


# Every teardown S4 reads names one of these words, or the word rm; every commit S5 reads names commit.
_TEARDOWN_WORDS = ("worktree", "branch", "update-ref")


def _named_guards(cmd: str) -> tuple[str, ...]:
    """The guards whose words are on the line at all ("S4", "S5", in that order), quotes and backslashes taken
    out first (`worktr''ee` still counts): a line without them is neither guard's (_runs_any)."""
    text = cmd.replace('"', "").replace("'", "").replace("\\", "")
    s4 = any(word in text for word in _TEARDOWN_WORDS) or _has_word(text, "rm")
    return ("S4",) * s4 + ("S5",) * ("commit" in text)


def _has_word(text: str, word: str) -> bool:
    """`word` stands in `text` as a word of its own: no letter, digit or underscore right beside it."""
    at = text.find(word)
    while at >= 0:
        end = at + len(word)
        if not _word_char(text[at - 1:at]) and not _word_char(text[end:end + 1]):
            return True
        at = text.find(word, at + 1)
    return False


def _word_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


# Before any file is read or any other module imported (design §4.0).
if __name__ == "__main__":
    _WATCHDOG.arm(_HOOK_T0 + _hook_budget() + _WATCHDOG_GRACE_S)
    _WATCHDOG.raw = _read_stdin()

import copy  # noqa: E402 - after the watchdog, see above
import importlib.util  # noqa: E402
import io  # noqa: E402
import random  # noqa: E402
import re  # noqa: E402
import urllib.request  # noqa: E402
from typing import NamedTuple  # noqa: E402

# The event being judged, for the user line a block shows (session dedup, language).
_EVENT_CTX: dict = {"session_id": "", "cwd": ""}
# Branch switches found by S5 in this run: (checkout, recorded branch, current HEAD).
_BRANCH_SWITCHES: list = []


def _sibling(filename: str):
    """Load a module file from next to this file, once per process; None if it cannot load.

    Named by file ("user_notice.py") so the installer check (I22) sees which
    siblings this hook needs shipped with it.
    """
    name = filename.removesuffix(".py")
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


def _hook_core():
    """The shared hook core next to this file; None if it cannot load."""
    return _sibling("hook_core.py")


def _drop_quoted(text: str) -> str:
    """Stand-in when the core cannot load: quoted text is left out, never injected raw."""
    return ""


def _load_sanitizer():
    """The shared cleaner; the stand-in plus one stderr line when the core is missing."""
    cleaner = getattr(_hook_core(), "_sanitize_inline", None)
    if cleaner is None:
        sys.stderr.write("[aiteam-hook] hook_core.py unavailable: quoted text omitted\n")
        return _drop_quoted
    return cleaner


def _user_notice():
    """The shared notice module next to this file; None if it cannot load."""
    return _sibling("user_notice.py")


def _block(message: str, catalog_id: str, params: dict, variant: str = "", key_variant: str = "") -> None:
    """Refuse the tool call and exit 2.

    stdout carries the deny: its reason is the user line, ``message`` goes to the
    model as context. stderr repeats ``message``; Claude Code reads it only when
    the stdout document is unusable (or the notice module failed to load), and
    then it also shows the hook command, so it is the fallback, never the plan.
    The document is rendered while the watchdog still stands by (rendering loads
    the notice module and reads its records), then written in one piece once this
    side holds the right to write; a watchdog answering already writes instead.
    """
    document = _rendered_block(message, catalog_id, params, variant, key_variant)
    _WATCHDOG.stand_down()
    if document:
        sys.stdout.write(document)
        sys.stdout.flush()
    sys.stderr.write(message)
    sys.exit(2)


def _rendered_block(message: str, catalog_id: str, params: dict, variant: str, key_variant: str) -> str:
    """The deny document user_notice writes for this block, caught instead of written ("" without one)."""
    notice = _user_notice()
    if notice is None:
        return ""
    session_id = _EVENT_CTX.get("session_id") or ""
    key = f"{catalog_id}:{session_id}:{key_variant}" if key_variant else ""
    rendered = io.StringIO()
    with contextlib.redirect_stdout(rendered):
        try:
            notice.emit_block(catalog_id, params, session_id=session_id, cwd=_EVENT_CTX.get("cwd") or os.getcwd(),
                              variant=variant, key=key, model_text=message)
        except Exception:
            pass
    return rendered.getvalue()


def _safe_session_id(session_id: str) -> str:
    """Strip anything that isn't alphanumeric, hyphen, or underscore to prevent path traversal."""
    return re.sub(r"[^a-zA-Z0-9_-]", "", session_id)


# Returned by _run_git_readonly when the probe never ran to completion (git
# missing, timeout, OS error). Distinct from a non-zero exit code, which means
# git ran and answered - see the docstring below for why collapsing the two is
# how a hard-block guard turns into a silent pass-through.
_GIT_UNAVAILABLE = -1


def _run_git_readonly(
    args: list[str], cwd: str, timeout: float = 5.0, stdin_text: str | None = None
) -> tuple[int, str]:
    """Run a read-only git command, returning (returncode, stripped stdout).

    Narrow scope: this only ever runs after a rare, already-matched command
    pattern (S4 teardown, S5 commit), never on every Bash call. The timeout is
    capped by the process deadline, so a chain of probes cannot outlive the
    5s limit Claude Code puts on this hook; once the deadline has passed no new
    probe is started at all.

    Three-state on purpose: `_GIT_UNAVAILABLE` means "the probe did not run", any
    other non-zero code means "git ran and said no". Those are not the same fact
    and callers must not merge them - the old two-state version made
    "git is not on PATH" and "this directory is not a repository" indistinguishable,
    so a hung or missing git read as "nothing to protect here" and the guard let
    dirty worktrees be deleted.

    `stdin_text` feeds `git rev-list --stdin`: the exclusion list can hold hundreds
    of refs in a real repo (210 in the sample that motivated this), well past what
    is safe to splice into an argv.

    A timed-out probe is killed together with its process group: killing only the
    direct child leaves any grandchild holding the output pipes open, and reading
    them to EOF would then block past the timeout that was supposed to end it.
    """
    import subprocess

    _note_step(f"git {' '.join(args[:2])}（{cwd}）")
    remaining = _deadline_remaining()
    if remaining is not None:
        if remaining <= 0:
            return _GIT_UNAVAILABLE, ""
        timeout = min(timeout, remaining)
    try:
        proc = subprocess.Popen(
            ["git", "-C", cwd] + args,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=(os.name == "posix"),
        )
    except Exception:
        return _GIT_UNAVAILABLE, ""
    try:
        out, _err = proc.communicate(input=stdin_text, timeout=timeout)
    except Exception:
        _kill_probe(proc)
        return _GIT_UNAVAILABLE, ""
    return proc.returncode, (out or "").strip()


def _kill_probe(proc) -> None:
    """Kill a git probe and everything it spawned, then reap it briefly."""
    import signal

    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except Exception:
        with contextlib.suppress(Exception):
            proc.kill()
    with contextlib.suppress(Exception):
        proc.communicate(timeout=0.2)


# ── S4: worktree teardown ──────────────────────────────────────────────────
#
# The command line is read here (the walk S3 and S5 share); whether tearing the
# targets down loses work is teardown_guard.py's, asked with this file's git
# runner and deadline.

# ── S4 command recognition: tokens, not one regex per spelling ────────────
#
# Regex-per-spelling was measured to leak, badly. `-ff`, `-f --`,
# `--delete --force`, `-D -f`, `git -C <dir> branch -D`, `cd <dir> && git branch -D`,
# a trailing `xargs git branch -D`, a backslash line continuation and a second
# operand after the first all slipped through while really destroying refs or
# worktrees. The failure mode is structural: every new spelling is a new hole,
# and a hole in a hard-block guard is a silent loss.
#
# So the command line is tokenized once and the teardown verbs are recognized on
# tokens: any leading-dash token is a flag, `--` ends the flag section, every
# operand is examined (not just the first), and an operand the tokenizer cannot
# pin down (variable, command substitution) blocks instead of being skipped. A
# variable assigned an absolute path earlier on the same line is pinned down: it
# is expanded before the tokens are read (_readings, shared with S5).

# A line that mentions Claude Code's worktree directory and recursively removes
# something it cannot name is read as removing worktrees (rm heuristics below).
_WORKTREES_MARKER = ".claude/worktrees"
# Directories that hold worktrees: Claude Code's, and the in-repo `.worktrees/` some
# repositories use. An rm operand inside one of them names a worktree. Only the first
# counts as a mention of the whole line: measured over 21 days of real commands,
# `.worktrees` in the line-mention heuristic added 11 blocks, all on scratch
# directories, and caught nothing.
_WORKTREE_CONTAINERS = (_WORKTREES_MARKER, ".worktrees")
_CONTAINER_RE = re.compile(r"(?:^|/)(?:\.claude/worktrees|\.worktrees)(?=/|$)")


def _container_in(text: str):
    """Where a worktree container is named in `text` (Windows separators read as /), or None."""
    return _CONTAINER_RE.search(text.replace("\\", "/"))


def _is_relative(path: str) -> bool:
    return not os.path.isabs(_expand_home(path))


class _Word(NamedTuple):
    raw: str  # as written, quotes and backslashes kept (the same for every field of one written word)
    value: str  # after expansion and quote removal
    dialectal: bool = False  # bash and zsh read it otherwise: an unquoted expansion one splits or globs


def _closing_paren(text: str, opening: int) -> int:
    """Index just past the `)` that closes the `(` at `text[opening]` (quotes inside skipped); the end when unclosed."""
    depth, j, quote = 0, opening, ""
    while j < len(text):
        ch = text[j]
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"`":
            quote = ch
        elif ch == "\\":
            j += 1
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return len(text)


def _split_words(text: str, names: "_Names | None" = None, splits: bool = True) -> list[_Word]:
    """The words of `text` as the shell splits them, each as written and after expansion and quote removal.

    The one place quotes and escapes are undone (POSIX): whitespace ends a word
    outside quotes; a backslash keeps the next character (and with a newline is a
    continuation); single quotes keep everything; inside double quotes a backslash
    escapes only $ ` " \\ and a newline. `$( ... )` and backquotes stay whole and
    untouched inside their word. Comments are gone already (_line_parts): a `#`
    is a character like any other (`/repo#1`). An unclosed quote runs to the end.

    Given the `names` the line knows, it is also the one place their references (`$W`, `${W}`) are expanded
    and split (design §3.5 table four): inside double quotes as they are; unquoted, split into fields at IFS
    in the bash reading (`splits`), kept whole in the zsh reading; in an assignment word never split. A
    reference left unexpanded stays as written: a value only known at runtime.
    """
    out = _Fields(_field_separators(names), splits)
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            out.end()
            i += 1
        elif ch == "\\":
            out.add(text[i : i + 2], "" if text[i + 1 : i + 2] == "\n" else text[i + 1 : i + 2])
            i += 2
        elif ch == "'":
            end = text.find("'", i + 1)
            end = n if end < 0 else end
            out.add(text[i : end + 1], text[i + 1 : end], held=True)
            i = end + 1
        elif ch == '"':
            value, end = _double_quoted(text, i + 1, names)
            out.add(text[i : end + 1], value, held=True)
            i = end + 1
        elif text[i : i + 2] in ("$(", "<(", ">("):  # a substitution: a runtime value, kept as written
            end = _closing_paren(text, i + 1)
            out.add(text[i:end], text[i:end])
            i = end
        elif ch == "`":
            end = text.find("`", i + 1)
            end = n - 1 if end < 0 else end
            out.add(text[i : end + 1], text[i : end + 1])
            i = end + 1
        elif (known := _known_reference(text, i, names)) is not None:
            out.expand(text[i : known[1]], known[0])
            i = known[1]
        else:
            out.add(ch, ch)
            i += 1
    out.end()
    return out.words


def _double_quoted(text: str, j: int, names: "_Names | None", closing: str | None = '"') -> tuple[str, int]:
    """(value, where it ends) of double-quoted text from `text[j]` up to its closing quote, or with `closing`
    None up to the end (a heredoc body, where `"` is a character like any other).

    A backslash escapes only $ ` \\ a newline and the closing quote; `$( ... )` stays whole; a reference to a
    name `names` knows is its value, never split.
    """
    escapable = ("$", "`", "\\", "\n", closing or "\\")
    value: list[str] = []
    n = len(text)
    while j < n and text[j] != closing:
        if text[j] == "\\" and text[j + 1 : j + 2] in escapable:
            value.append("" if text[j + 1] == "\n" else text[j + 1])
            j += 2
        elif text[j : j + 2] == "$(":
            end = _closing_paren(text, j + 1)
            value.append(text[j:end])
            j = end
        elif (known := _known_reference(text, j, names)) is not None:
            value.append(known[0])
            j = known[1]
        else:
            value.append(text[j])
            j += 1
    return "".join(value), j


def _known_reference(text: str, i: int, names: "_Names | None") -> tuple[str, int] | None:
    """(value, index past it) of a reference at `text[i]` to a name `names` knows; None for anything else."""
    if names is None or text[i] != "$":
        return None
    ref = _VAR_REF_RE.match(text, i)
    value = names.get(ref.group(1) or ref.group(2)) if ref else None
    return None if value is None else (value, ref.end())


class _Dialect(NamedTuple):
    """How one shell reads a line where shells differ (design §3.5, the two readings)."""

    splits: bool  # an unquoted expansion is split at IFS (table four); zsh keeps it whole
    lastpipe: bool  # the last element of a pipeline runs in this shell (table one)
    background_list: bool  # `&` puts its whole and-or list in the background; zsh only the last pipeline


_BASH = _Dialect(splits=True, lastpipe=False, background_list=True)  # sh and dash alike
_ZSH = _Dialect(splits=False, lastpipe=True, background_list=False)
_KSH = _Dialect(splits=True, lastpipe=True, background_list=True)
# Which shell runs the line is not known: Claude Code runs the user's login shell (zsh on macOS), Codex and
# Linux often bash. The line is read once per dialect (_readings); a test may narrow this to one.
_READINGS = (_BASH, _ZSH)

# Field splitting (design §3.5 table four).
_DEFAULT_IFS = " \t\n"
_IFS_BLANKS = frozenset(_DEFAULT_IFS)
_GLOB = frozenset("*?[")
_ASSIGNMENT_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")


def _ifs_delimiter(ifs: str) -> "re.Pattern":
    """What splits an unquoted expansion under IFS `ifs` (POSIX), captured: a run of its blanks, or one of
    its other characters with the blanks around it."""
    blanks = f"[{re.escape(''.join(sorted(set(ifs) & _IFS_BLANKS)))}]" if set(ifs) & _IFS_BLANKS else ""
    others = "".join(sorted(set(ifs) - _IFS_BLANKS))
    around = f"{blanks}*" if blanks else ""
    alternatives = ([f"{around}[{re.escape(others)}]{around}"] if others else []) + ([f"{blanks}+"] if blanks else [])
    return re.compile(f"({'|'.join(alternatives)})")


_DEFAULT_DELIMITER = _ifs_delimiter(_DEFAULT_IFS)


def _field_separators(names: "_Names | None") -> str | None:
    """IFS as the line leaves it, for splitting an unquoted expansion; None when it cannot be told.

    Only a word naming IFS changes it: a line that never does leaves the default every shell starts with, a
    prefix assignment (`IFS=: read`) sets it for its one command only. read, printf -v and the like assign
    the names they are given, whatever else the walk forgets on their account (design §7.2: eval and source
    setting IFS out of sight are not modelled).
    """
    if names is None:
        return _DEFAULT_IFS
    value = names.get("IFS")
    if value is not None:
        return value
    return _DEFAULT_IFS if names.why.get("IFS", _WHY_PREFIX) == _WHY_PREFIX else None


class _Fields:
    """The words _split_words has read, and the written word it is reading, split into fields."""

    def __init__(self, ifs: str | None, splits: bool):
        self.words: list[_Word] = []
        self.ifs = ifs  # what an unquoted expansion splits at (None: it cannot be told)
        self.splits = splits  # the bash reading (sh, dash, ksh alike); False: the zsh reading
        self.delimiter = None if not ifs else _DEFAULT_DELIMITER if ifs == _DEFAULT_IFS else _ifs_delimiter(ifs)
        self.named = False  # a command name has been read: a NAME=... word after it is an argument
        self.declares = False  # ... and it declares names (export, local ...): its NAME=... arguments assign
        self._start()

    def _start(self) -> None:
        self.raw: list[str] = []
        self.fields: list[str] = []  # the fields the written word has ended (an unquoted expansion ends them)
        self.value: list[str] = []  # the field being read
        self.held = False  # it holds a quoted piece: a word even when empty
        self.dialectal = False

    def add(self, raw: str, value: str, held: bool = False) -> None:
        """A piece no shell splits: a character, a quoted string, a substitution."""
        self.raw.append(raw)
        self.value.append(value)
        self.held = self.held or held

    def expand(self, raw: str, value: str) -> None:
        """An unquoted reference to a known value, read the way the shell at hand reads it."""
        assigns = (not self.named or self.declares) and _ASSIGNMENT_WORD_RE.match("".join(self.raw))
        dialectal = not assigns and (self.ifs is None or bool(set(value) & (set(self.ifs) | _GLOB)))
        self.dialectal = self.dialectal or dialectal
        self.raw.append(raw)
        if not (dialectal and self.splits):
            self.value.append(value)  # nothing to split, an assignment, or zsh: the value as it is
        elif self.ifs is None or _GLOB & set(value):
            self.value.append(raw)  # split at an IFS the line leaves unknown, or globbed: a runtime value
        else:
            pieces = self.delimiter.split(value)  # field, delimiter, field, ..., field
            self.value.append(pieces[0])
            for delimiter, field in zip(pieces[1::2], pieces[2::2]):
                self._end_field(keep_empty=not _IFS_BLANKS.issuperset(delimiter))
                self.value.append(field)

    def _end_field(self, keep_empty: bool = False) -> None:
        text = "".join(self.value)
        if text or self.held or keep_empty:  # a blank delimiter makes no empty field, any other one does
            self.fields.append(text)
        self.value, self.held = [], False

    def end(self) -> None:
        """The written word is over: its fields become words."""
        if not self.raw:
            return
        self._end_field()
        written = "".join(self.raw)
        self.words += [_Word(written, field, self.dialectal) for field in self.fields]
        if self.fields and not self.named and not _ASSIGNMENT_WORD_RE.match(written) \
                and written not in _RESERVED_LEADERS:
            self.named, self.declares = True, self.fields[0] in _ASSIGNING_BUILTINS
        self._start()


def _is_indeterminate_token(tok: str) -> bool:
    """A token whose real value only exists at runtime.

    Variables, command and process substitution (`<( ... )` is a /dev/fd path),
    `find -exec`'s `{}` placeholder, and the tilde forms other than `~` and `~/`
    (`~+`, `~-`, `~user` hang on the shell's state or another user's home): the
    guard cannot resolve any of them, which is exactly why they must not be quietly
    skipped.
    """
    return ("$" in tok or "`" in tok or "{}" in tok or "<(" in tok or ">(" in tok
            or (tok.startswith("~") and tok != "~" and not tok.startswith("~/")))


# Same-line literal assignments (task 3adfedf9): `W=/abs/path; git -C "$W" commit`
# and `W=/abs/path && cd "$W"` name their directory as plainly as the literal does,
# so S4 and S5 read them that way. A name is remembered only from a command that
# certainly runs in this shell and assigns it a literal outright (plainly or through
# an assigning builtin; a relative path too since task 8fd94cd7, ruling D5: it is
# read against the directory where it is used, as the shell does); after && it
# holds for the rest of that chain. Any
# other word that may assign it - after ||, in a pipeline or background job, inside a
# compound structure, as a prefix assignment or an append (+=) - forgets it, and so
# does a command that can rebind names out of sight. A subshell restores the names
# it was entered with. References are expanded, and split, where words are read
# (_split_words). Every name the walk does not know carries the reason, for the
# block that has to say which variable it could not read and why.
_ASSIGNMENT_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(\+?)=(.*)", re.S)
_VAR_REF_RE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
_ASSIGNING_BUILTINS = frozenset({"export", "declare", "typeset", "readonly", "local"})
_REBINDING_COMMANDS = frozenset({"eval", "source", ".", "read", "unset", "mapfile", "readarray", "getopts"})
_NOT_LITERAL = frozenset("$`\\\"'\n")

_WHY_NEVER_ASSIGNED = "这一行里没有给它赋值，值来自环境或更早的命令"
_WHY_AFTER_AND = "在 && 之后赋值，只在那条 && 链内可信"
_WHY_MAYBE_SKIPPED = "在 || 之后赋值，可能没有执行"
_WHY_DETACHED = "在管道或后台命令里赋值，那是另一个子 shell，赋的值带不出来（zsh 的管道末段除外，按不可信读）"
_WHY_IN_BODY = "在 if/while/for/case/花括号等复合结构里赋值，可能没有执行"
_WHY_LOOP_NOT_UNROLLED = "是循环变量，循环的词表不是纯字面量（含变量、通配或花括号）或多于 32 个，值要到运行时才确定"
_WHY_LOOP_MAY_NOT_RUN = (
    "在循环里取值或赋值，而循环可能没执行或没跑完（在 &&、||、管道之后，在条件或函数里，或循环体里有 "
    "break/continue），出了循环就判不出"
)
_WHY_NOT_LITERAL = "赋的值含变量、命令替换或转义，不是字面量"
_WHY_ATTRIBUTES = "经 declare/typeset 或带选项的 export/local/readonly 赋值或加了属性（-i 会做算术），不一定是字面量"
_WHY_ARITHMETIC = "被算术运算（(( )) 或 let 里的 ++、--、赋值运算符）改写"
_WHY_LOOP_EARLY_EXIT = "在含 break/continue 的循环体里赋值，下一轮可能没执行到这里"
_WHY_PREFIX = "是前缀赋值，只对紧跟的那条命令生效"
_WHY_EVAL_PREFIX = "是交给 eval 的前缀赋值，按前缀赋值不可信；bash 导出给 eval 跑的命令，zsh、ksh、dash 不导出"
_WHY_APPEND = "用 += 追加赋值"
_WHY_REBOUND = "可能被 eval/read/source/unset/let/printf -v 等命令改写"
_WHY_SUBSHELL = "在子 shell ( ) 里赋值，出了括号就失效"
_WHY_CHILD_SHELL = "在交给另一个 shell 执行的脚本里（bash -c 等），本行的变量没有导出就看不到"
_WHY_LATER = "trap 的命令在收到信号或退出时才执行，那时在哪个目录、变量是什么值都判不出"
_ANY_NAME = ""  # the reason for every name nothing more specific is known about


class _Names:
    """The names the walk knows a literal value for, and why it does not know the others."""

    def __init__(self, known: dict[str, str] | None = None, why: dict[str, str] | None = None,
                 attributed: set[str] | None = None, default: str = _WHY_NEVER_ASSIGNED):
        self.known = dict(known or {})
        self.why = dict(why or {})
        self.attributed = set(attributed or ())  # given attributes (`declare -i`): a later assignment may compute
        self.default = default  # why a name the line never touched is unknown

    def __bool__(self) -> bool:
        return bool(self.known)

    def copy(self) -> "_Names":
        return _Names(self.known, self.why, self.attributed, self.default)

    def get(self, name: str) -> str | None:
        return self.known.get(name)

    def set(self, name: str, value: str) -> None:
        self.known[name] = value
        self.why.pop(name, None)

    def forget(self, name: str, why: str) -> None:
        self.known.pop(name, None)
        self.why[name] = why

    def forget_all(self, why: str) -> None:
        for name in list(self.known):
            self.forget(name, why)
        self.why[_ANY_NAME] = why

    def touched(self, name: str) -> bool:
        """The line may have set `name`: it is known, was forgotten, or every name was (eval, read ...)."""
        return name in self.known or name in self.why or _ANY_NAME in self.why

    def leave_subshell(self, inner: "_Names") -> None:
        """Back from `( ... )`: what was assigned inside is gone again."""
        for name in inner.known:
            if name not in self.known:
                self.why[name] = _WHY_SUBSHELL

    def swept_since(self, outer: "_Names") -> str | None:
        """Why the code run since these names were `outer` may have set any name out of sight (eval, read, source:
        forget_all); None when it could not."""
        anything = self.why.get(_ANY_NAME)
        return anything if anything is not None and anything != outer.why.get(_ANY_NAME) else None

    def after_detached(self, outer: "_Names", here: bool) -> "_Names":
        """These names were `outer` until code that ran apart from the rest of the line (a pipeline element, a
        background job: _Walk._end) took over: `outer` again, with each name that code assigned not trusted
        (design §3.2). What it may have set out of sight counts only `here`, when it ran in this shell (zsh's
        last pipeline element): code in a subshell of its own cannot set this shell's names (table one)."""
        names = outer.copy()
        names.attributed |= self.attributed
        swept = self.swept_since(outer)
        if swept is not None and here:
            names.forget_all(swept)
        for name in (set(self.known) | set(self.why)) - {_ANY_NAME}:
            changed = self.known.get(name) != outer.known.get(name) or self.why.get(name) != outer.why.get(name)
            only_swept = not here and name not in self.known and self.why.get(name) == swept
            if changed and not only_swept:
                names.forget(name, _WHY_DETACHED)
        return names

    def explain(self, name: str) -> str:
        return self.why.get(name) or self.why.get(_ANY_NAME) or self.default


def _assignment_doubt(certain: bool, standalone: bool, append: str, value: str) -> str:
    """Why an assignment is not taken as its name's value ("" when it is)."""
    if not certain:
        return _WHY_MAYBE_SKIPPED
    if not standalone:
        return _WHY_PREFIX
    if append:
        return _WHY_APPEND
    if _NOT_LITERAL & set(value):  # empty is a literal too: unquoted, it expands to no word at all
        return _WHY_NOT_LITERAL
    return ""


# The executor table (task 8fd94cd7, design §3.5 table three): the commands that run a command named in
# their arguments, and where that command is. The one list of them, read by _runs alone: the arguments of
# any other command are data (`ssh host git ...`, `grep "rm -rf" .`), and a command word only known at
# runtime (`$G branch -D x`) is read the same way. Reserved words and assignments before a command word
# are skipped at every level (`time IFS= read`, `env A=1 git`).
_RESERVED_LEADERS = frozenset({"if", "while", "until", "then", "do", "else", "elif", "!", "{", "("})


class _Executor(NamedTuple):
    """How one executor hands a command over."""

    how: str  # "argv": the words after its options; "line": those words joined into one shell line;
    #          "shell": the script of -c, else what it reads on stdin; "find": each -exec ... ; command;
    #          "later": its first operand, a shell line run later (on a signal or at exit)
    takes_value: frozenset = frozenset()  # options that take the next word as their value
    leading: int = 0  # operands before the command (timeout's duration, flock's lock file)
    chdir: frozenset = frozenset()  # options whose value is the directory the command runs in
    here: bool = False  # what it runs runs in this shell, builtins and cd included
    names_only: frozenset = frozenset()  # options under which it runs nothing (`command -v`, `bash --version`)
    ends: frozenset = frozenset()  # words that end the command it is handed (parallel's :::)
    dialect: _Dialect | None = None  # the shell its line runs in; None: the reading at hand (design §3.5)


_SHELL = _Executor("shell", frozenset({"-o", "+o", "-O", "+O", "--rcfile", "--init-file"}),
                   names_only=frozenset({"-n", "--version", "--help"}), dialect=_BASH)
_EXECUTORS: dict[str, _Executor] = {
    "command": _Executor("argv", here=True, names_only=frozenset({"-v", "-V"})),
    "builtin": _Executor("argv", here=True),
    "time": _Executor("argv", frozenset({"-o", "-f", "--output", "--format"}), here=True),
    "exec": _Executor("argv", frozenset({"-a"})),
    "nohup": _Executor("argv"),
    "chronic": _Executor("argv"),
    "unbuffer": _Executor("argv"),
    "env": _Executor("argv", frozenset({"-u", "--unset", "-S", "--split-string", "-P"}),
                     chdir=frozenset({"-C", "--chdir"})),
    "sudo": _Executor("argv", frozenset({"-u", "-g", "-C", "-h", "-p", "-r", "-t", "-T", "-U", "--user", "--group",
                                         "--host", "--prompt", "--role", "--type", "--other-user", "--close-from",
                                         "--command-timeout"}), chdir=frozenset({"-D", "--chdir"})),
    "doas": _Executor("argv", frozenset({"-u", "-C"})),
    "nice": _Executor("argv", frozenset({"-n", "--adjustment"})),
    "ionice": _Executor("argv", frozenset({"-c", "-n", "-p", "-P", "-u", "--class", "--classdata"})),
    "stdbuf": _Executor("argv", frozenset({"-i", "-o", "-e"})),
    "caffeinate": _Executor("argv", frozenset({"-t", "-w"})),
    "xargs": _Executor("argv", frozenset({"-I", "-L", "-n", "-P", "-s", "-E", "-d", "-a", "--arg-file", "--delimiter",
                                          "--max-args", "--max-procs", "--max-chars", "--max-lines", "--eof",
                                          "--process-slot-var"})),
    "timeout": _Executor("argv", frozenset({"-s", "--signal", "-k", "--kill-after"}), leading=1),
    "flock": _Executor("argv", frozenset({"-w", "--wait", "--timeout", "-E", "--conflict-exit-code"}), leading=1),
    "watch": _Executor("line", frozenset({"-n", "--interval", "-q", "--equexit"}), dialect=_BASH),  # sh -c
    "parallel": _Executor("line", frozenset({"-j", "--jobs", "-P", "-S", "--sshlogin", "-a", "--arg-file", "-d",
                                             "--delimiter", "-n", "--max-args", "-N", "-I", "-E", "-C", "--colsep",
                                             "--joblog", "--results", "--tmpdir", "--timeout", "--delay", "-L",
                                             "--max-lines"}),
                          chdir=frozenset({"--wd", "--workdir"}), ends=frozenset({":::", ":::+", "::::", "::::+"})),
    "find": _Executor("find"),
    "eval": _Executor("line", here=True),
    "trap": _Executor("later"),
    **dict.fromkeys(("sh", "bash", "dash"), _SHELL),
    "ksh": _SHELL._replace(dialect=_KSH),
    "zsh": _SHELL._replace(dialect=_ZSH),
}
_FIND_EXEC = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_NESTING_LIMIT = 3  # shell lines inside shell lines read at most this deep; deeper is "cannot tell"
# Command substitutions nest in the line's own text (`$(basename $(dirname $(dirname $d)))`): a level more costs
# one more pass over that text. Read this deep, apart from _NESTING_LIMIT; 21 days of real commands went to 4.
_SUBSTITUTION_LIMIT = 8
_CHAIN_LIMIT = 16  # executors one command may be handed through on one word list; the next is a program of its own


class _Run(NamedTuple):
    """A command a simple command runs, as a slice of its words (_runs)."""

    at: int  # index of its command word
    end: int  # index just past its last word
    dirs: tuple = ()  # what the executors it runs under move it into, as written ("{}": find -execdir)
    here: bool = True  # it runs in this shell: under no executor but command, builtin, time, eval
    via: tuple = ()  # the executors it runs under, outermost first
    waiting: bool = False  # an executor whose command has not come yet (`time` before its `(`)
    assigns: tuple = ()  # the assignments it is run with (`GIT_DIR=x git`, `env GIT_DIR=x git`), in order


# Where a handed-over shell line runs, which decides what it sees of the line and what it leaves behind.
_IN_THIS_SHELL = "this shell"  # eval: the line's names, and a place it moves is the line's
_IN_SUBSHELL = "subshell"  # a command or process substitution: the line's names, nothing comes back out
_IN_CHILD = "child"  # another process (`bash -c`, watch): none of the line's names, nothing comes back out
_LATER = "later"  # trap: run on a signal or at exit, where and with which values the line cannot tell


class _Script(NamedTuple):
    """A shell line a command hands over (`bash -c`, eval, a command substitution): read as a line of its own."""

    text: str  # the line, its words as the reader has them (the walk: known names expanded, table four)
    dirs: tuple
    via: tuple
    scope: str = _IN_CHILD
    dialect: _Dialect | None = None  # the shell it runs in (_Executor.dialect); None: the reading at hand
    assigns: tuple = ()  # the assignments the command handing it over runs with (_Run.assigns): its environment


def _levels_into(script: _Script, depth: int, substituted: int) -> tuple[int, int] | None:
    """The (depth, substituted) a shell line handed over at those levels is read at; None past _NESTING_LIMIT or
    _SUBSTITUTION_LIMIT, where it is read like a script the line does not hold (_script): not at all."""
    if script.scope == _IN_SUBSHELL:
        return (depth, substituted + 1) if substituted < _SUBSTITUTION_LIMIT else None
    return (depth + 1, substituted) if depth < _NESTING_LIMIT else None


def _runs(words: list[str], stdin: str = "") -> tuple[list[_Run], list[_Script]]:
    """What a simple command runs: its command word and every command an executor hands over, in order;
    and the shell lines handed over, which are read as lines of their own. The one reader of _EXECUTORS.

    `stdin` is the script its standard input holds (_drop_redirections): a shell with no script of its own runs it.
    """
    runs: list[_Run] = []
    scripts: list[_Script] = []
    _read_run(words, 0, _Run(0, len(words)), stdin, runs, scripts)
    return runs, scripts


def _read_run(words, i, under: _Run, stdin, runs, scripts) -> None:
    """The command at or after `words[i]`, up to `under.end`, run under `under`'s executors.

    An executor that hands over the rest of its words is followed in a loop, one more level of `under`
    each; past _CHAIN_LIMIT levels (`sudo sudo ...`, `find -exec find -exec ...`) an executor is a program
    of its own, its arguments data, like a script the line does not hold (_script).
    """
    i, under = _past_leaders(words, i, under)
    while i < under.end:
        name = _program_name(words[i])
        executor = _EXECUTORS.get(name) if len(under.via) < _CHAIN_LIMIT else None
        run = under._replace(at=i)
        if executor is None:
            runs.append(run)
            return
        # A path (`/usr/bin/time`) is a program of its own, never the shell's keyword or builtin.
        inner = under._replace(at=i, here=under.here and executor.here and words[i] == name, via=under.via + (name,))
        if executor.how == "find":
            runs.append(run)
            _read_find(words, i + 1, inner, runs, scripts)
            return
        j, dirs, options = _executor_options(words, i + 1, under.end, executor)
        inner = inner._replace(dirs=inner.dirs + dirs)
        if executor.names_only & options:  # `command -v X` says what X is, `bash --version` prints: neither runs
            runs.append(run)
            return
        if executor.how == "argv":
            i, under = _past_leaders(words, j + executor.leading, inner)
            if i < under.end:
                continue
            runs.append(run._replace(waiting=True))  # its command is still to come, or it runs none (`env A=1`)
            return
        runs.append(run)
        scripts.extend(script._replace(dialect=executor.dialect)
                       for script in _handed_over(executor, words, j, inner, options, stdin))
        return


def _handed_over(executor: _Executor, words, j, under: _Run, options: set, stdin: str) -> list[_Script]:
    """The shell lines a shell, line or later executor hands over, its options read up to `words[j]`."""
    if executor.how == "shell":
        return _shell_script(words, j, under, options, stdin)
    if executor.how == "line":
        return _line_scripts(words, j, under, executor.ends)
    if j < under.end and words[j] not in ("", "-"):  # trap's line; `trap - INT`, `trap '' INT` reset or ignore
        return [script._replace(scope=_LATER) for script in _script(words[j], under)]
    return []


def _past_leaders(words, i, under: _Run) -> tuple[int, _Run]:
    """Past the reserved words and assignments before a command word (`time IFS= read`, `env A=1 git`); the
    assignments go with the command they are run with (_Run.assigns)."""
    start = i
    while i < under.end and (words[i] in _RESERVED_LEADERS or _ASSIGNMENT_RE.fullmatch(words[i])):
        i += 1
    assigns = tuple(word for word in words[start:i] if word not in _RESERVED_LEADERS)
    return i, (under._replace(assigns=under.assigns + assigns) if assigns else under)


def _executor_options(words, j, end, executor: _Executor) -> tuple[int, tuple, set]:
    """Past an executor's options from `words[j]`: (index after them, the directories its chdir options name,
    the options given, a short cluster as its letters: `-lc` is -l and -c). A short option that takes a value
    ends its cluster (`-uroot`)."""
    dirs: tuple = ()
    options: set = set()
    prefixes = "-+" if executor.how == "shell" else "-"
    valued = executor.takes_value | executor.chdir
    while j < end:
        word = words[j]
        if word == "--":
            return j + 1, dirs, options
        if len(word) < 2 or word[0] not in prefixes:
            break
        if word.startswith("--"):
            option, equals, value = word.partition("=")
            attached = value if equals else None
            options.add(option)
        else:
            cut = next((k for k in range(1, len(word)) if word[0] + word[k] in valued), len(word) - 1)
            options.update(word[0] + letter for letter in word[1:cut + 1])
            option, attached = word[0] + word[cut], word[cut + 1:] or None
        if option in valued and attached is None:
            attached = words[j + 1] if j + 1 < end else ""
            j += 1
        if option in executor.chdir:
            dirs += (attached,)
        j += 1
    return j, dirs, options


def _script(text: str, under: _Run) -> list[_Script]:
    """The shell line `text` that `under`'s executor hands over, as a list of one; none when there is no text (a
    script read from a pipe or a file). What it holds is visible as far as the reader expanded it (table four):
    the walk reads `bash -c "$CMD"` with CMD's literal value. A part still only known at runtime (`bash -c "$X"`,
    `eval "$(ssh-agent -s)"`) reads as a command word that is a runtime value: its arguments are data, like
    `./cleanup.sh` (design §3.5, the channels; the maintainer's ruling of 2026-11-30)."""
    if not text.strip():
        return []
    return [_Script(text, under.dirs, under.via, _IN_THIS_SHELL if under.here else _IN_CHILD, assigns=under.assigns)]


def _shell_script(words, j, under: _Run, options: set, stdin: str) -> list[_Script]:
    """The script a shell runs: -c's operand, or what it reads on stdin (_script); [] for a script file."""
    if "-c" in options:
        return _script(words[j], under) if j < under.end else []
    if j < under.end and "-s" not in options:
        return []  # a script file: what it holds is not on the line, its arguments are data
    return _script(stdin, under)


def _line_scripts(words, j, under: _Run, ends: frozenset) -> list[_Script]:
    """eval's, watch's, parallel's line: the words after the options joined (as the executor does), up to an end
    word; with none before it, each argument after `:::` is a line of its own (_script). Commands parallel takes
    from a file or stdin are not on the line."""
    stop = next((k for k in range(j, under.end) if words[k] in ends), under.end)
    if j < stop:
        return _script(" ".join(words[j:stop]), under)
    if stop == under.end or words[stop].startswith("::::"):  # nothing to run, or commands from stdin or files
        return []
    return [script for word in words[stop + 1:under.end] if word not in ends for script in _script(word, under)]


def _read_find(words, k, under: _Run, runs, scripts) -> None:
    """Each command of find's -exec, -execdir, -ok, -okdir, up to its `;` (or a `+` right after `{}`)."""
    while k < under.end:
        if words[k] not in _FIND_EXEC:
            k += 1
            continue
        stop = next((m for m in range(k + 1, under.end)
                     if words[m] == ";" or (words[m] == "+" and words[m - 1] == "{}")), under.end)
        dirs = under.dirs + (("{}",) if words[k] in ("-execdir", "-okdir") else ())  # where it found the entry
        _read_run(words, k + 1, under._replace(end=stop, dirs=dirs), "", runs, scripts)
        k = stop + 1


def _command_word(words: list[str], runs: list[_Run] | None = None) -> tuple[str, int, bool]:
    """(name, index, runs in this shell) of the command a simple command runs: the first of its runs (_runs).

    The name is "" when it runs none: it only assigns.
    """
    runs = _runs(words)[0] if runs is None else runs
    return (words[runs[0].at], runs[0].at, runs[0].here) if runs else ("", len(words), True)


def _command_name(words: list[str]) -> tuple[str, int]:
    """(name, index) of the command a simple command runs (_command_word)."""
    name, at, _here = _command_word(words)
    return name, at


def _rebinds(words: list[str], runs: list[_Run]) -> bool:
    """A command among `runs` (_runs) that runs in this shell and may assign names out of sight: eval, read,
    source and `.`, `printf -v` and the like. Only a command word counts: `git add .` sources nothing."""
    return any(run.here and (words[run.at] in _REBINDING_COMMANDS
                             or (words[run.at] == "printf" and _printf_assigns(words[run.at + 1:run.end])))
               for run in runs)


def _printf_assigns(args: list[str]) -> bool:
    """`printf -v NAME ...`: among the options before its format, one assigns a name."""
    for word in args:
        if not word.startswith("-") or word == "--":
            return False
        if word.startswith("-v"):
            return True
    return False


# Rule for a known literal (review 3): only a plain `VAR=literal`, or `export`,
# `local`, `readonly` without options before `VAR=literal`. declare and typeset
# always, the other three with any option (-i, -n, -l, -u, -a, -A ...), give names
# attributes under which a later value may be computed: those names stay unknown
# for the rest of the line.
_ATTRIBUTE_BUILTINS = frozenset({"declare", "typeset"})
_PLAIN_EXPORTERS = frozenset({"export", "local", "readonly"})


# An arithmetic assignment: `N++`, `--N`, `N = 1`, `N += 1`, `N <<= 1` (not `==`, `<=`, `>=`, `!=`).
_ARITHMETIC_ASSIGNMENT_RE = re.compile(
    r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:\+\+|--|(?:<<|>>|[-+*/%&^|])?=(?!=))|(?:\+\+|--)\s*([A-Za-z_][A-Za-z0-9_]*)")


def _arithmetic_expression(tokens: list[str]) -> str | None:
    """The expression of an arithmetic command (`(( ... ))`, `let ...`); None for any other command."""
    head, at = _command_name(tokens)
    if head == "let":
        return " ".join(tokens[at + 1:])
    if head.startswith("(("):
        return " ".join(tokens[at:])
    return None


def _forget_arithmetic(expression: str, names: _Names) -> None:
    """Forget every name an arithmetic expression assigns; all of them when it cannot be told (`$`, `[`)."""
    if any(ch in expression for ch in "$[`"):
        names.forget_all(_WHY_ARITHMETIC)
        return
    for target, prefixed in _ARITHMETIC_ASSIGNMENT_RE.findall(expression):
        names.forget(target or prefixed, _WHY_ARITHMETIC)


def _declared_names(args: list[str]) -> list[str]:
    """The names a declare/typeset/export/local/readonly argument list sets or gives attributes to."""
    names = []
    for word in args:
        name = word.split("=", 1)[0].removesuffix("+")
        if not word.startswith(("-", "+")) and _ASSIGNMENT_RE.fullmatch(name + "="):
            names.append(name)
    return names


def _note_assignments(tokens: list[str], runs: list[_Run], names: _Names, certain: bool
                       ) -> tuple[bool, list[str]]:
    """Update `names` from one simple command and what it runs (`runs`): (does it only assign, the names it
    remembered).

    `certain`: whenever a later command of its chain runs, it ran (not after ||; _Walk._join). An assigning
    builtin an executor runs elsewhere (`sudo export W=x`) assigns nothing here.
    """
    head, at, here = _command_word(tokens, runs)
    if _rebinds(tokens, runs):
        names.forget_all(_WHY_REBOUND)
        return False, []
    expression = _arithmetic_expression(tokens)
    if expression is not None:
        _forget_arithmetic(expression, names)
        return False, []
    for prefix in filter(None, map(_ASSIGNMENT_RE.fullmatch, tokens[:at])):
        names.forget(prefix.group(1), _WHY_PREFIX)  # temporary, or kept by a special builtin: not trusted
    args = tokens[at + 1:]
    if here and (head in _ATTRIBUTE_BUILTINS
                 or (head in _PLAIN_EXPORTERS and any(a.startswith(("-", "+")) for a in args))):
        if any("n" in a[1:] for a in args if a.startswith(("-", "+")) and not a.startswith("--")):
            names.forget_all(_WHY_REBOUND)  # a nameref makes another name an alias
        for name in _declared_names(args):
            names.attributed.add(name)
            names.forget(name, _WHY_ATTRIBUTES)
        return False, []
    exporting = here and head in _PLAIN_EXPORTERS
    assignments = [m for m in map(_ASSIGNMENT_RE.fullmatch, args if exporting else tokens) if m]
    pure = not head
    recorded = []
    for m in assignments:
        name, append, value = m.groups()
        doubt = _WHY_ATTRIBUTES if name in names.attributed else _assignment_doubt(
            certain, pure or exporting, append, value)
        if doubt:
            names.forget(name, doubt)
        else:
            names.set(name, value)
            recorded.append(name)
    return pure, recorded


def _forget_assigned(tokens: list[str], runs: list[_Run], names: _Names, why: str = _WHY_IN_BODY) -> None:
    """Where nothing is tracked, every name a word may assign is forgotten."""
    if _rebinds(tokens, runs):
        names.forget_all(_WHY_REBOUND)
    expression = _arithmetic_expression(tokens)
    if expression is not None:
        _forget_arithmetic(expression, names)
    head, at = _command_name(tokens)
    if head in _ATTRIBUTE_BUILTINS | _PLAIN_EXPORTERS:
        names.attributed.update(_declared_names(tokens[at + 1:]))
    for tok in tokens:
        assigned = _ASSIGNMENT_RE.fullmatch(tok)
        if assigned:
            names.forget(assigned.group(1), why)


# Where a cd leaves the shell (final review, task 8fd94cd7): one reading, for S4 and S5.
#   - A bare `cd` goes to $HOME, like `cd ~`.
#   - `cd -` goes back to $OLDPWD, a runtime value.
#   - A target the line cannot pin down (a name it does not know, a substitution,
#     `~user`) leaves the place unknown. A name whose value the line knows (a literal
#     assignment, a literal for loop) reads as that literal, a relative one against
#     the place the walk is at: `cd X && Y` runs Y at X, since a cd that fails ends
#     the chain; after `;` or a newline a literal and a known value are trusted alike
#     (a place that is not there when the guard looks is _place_of's to judge).
#   - More than one operand (`cd a b`, or a value split into several): bash refuses it,
#     zsh swaps a part of $PWD; where the shell is, is unknown.
#   - Only a cd that runs in this shell moves it (_Run.here): `command cd`, `builtin cd`,
#     `time cd` are the builtin; `env cd`, `nohup cd`, `exec cd`, `sudo cd` run an
#     external program (macOS has /usr/bin/cd) and the shell stays where it is;
#     `command -v cd` only says what cd is.
# `$PWD` is the place the walk is at, while it knows it (_Walk._with_pwd).


def _cd_destination(words: list[str], at: int) -> tuple[str, str]:
    """Where the `cd` at `words[at]` takes the shell: (the directory as a word, "") or ("", what makes it unknown).

    `words` are expanded with the names the line knows, so a known value is a literal here.
    """
    i = at + 1
    while i < len(words) and words[i].startswith("-") and words[i] != "-":
        i += 1
        if words[i - 1] == "--":
            break
    if i == len(words):
        return "~", ""
    if i + 1 < len(words):
        return "", _CD_OPERANDS.format(operands=" ".join(words[i:]))
    target = words[i]
    if target == "-":
        return "", "$OLDPWD"
    if _is_indeterminate_token(target):
        return "", target
    return target, ""


# Scopes (task 3adfedf9, Leader's ruling): compound syntax is paired, not parsed.
# A subshell `( ... )` saves the directory and the known names on entry and restores
# them at its `)`, so nothing inside leaks out. Inside any other compound structure
# (if/while/until/for/select/case, `{ ... }`, a function body) a change of a name or
# of the directory may or may not run, so it makes that name or the directory
# unknown, and any `git checkout`/`git switch` there counts as a branch switch. At
# depth 0 the line is read precisely again; a change after && holds for the rest of
# its chain only. A line whose brackets or keywords do not pair up has an unknown target.
_BODY_OPENERS = {"if": "if", "while": "loop", "until": "loop", "for": "loop", "select": "loop", "case": "case"}
_BODY_MIDDLES = {"then": "if", "elif": "if", "else": "if", "do": "loop"}
_BODY_CLOSERS = {"fi": "if", "done": "loop", "esac": "case"}
_DIRECTORY_CHANGERS = frozenset({"cd", "pushd", "popd"})
_SUCCEEDING = frozenset({"true", ":"})  # commands that succeed for sure (assignments too)
_MOVED_UNSURE = "复合结构或条件执行里换了目录"
_CD_OPERANDS = "cd 带了不止一个操作数（{operands}），bash 会报错不动、zsh 会替换当前路径里的一段，换到哪里判不出"
_MOVED_BY_EVAL = "eval 执行的脚本可能换了目录"
UNPAIRED = "命令行里的括号或复合语法关键词不成对"


class _PartText:
    """The text of the part being read, with what the reader asks of it kept up as it grows.

    Its words (split on whitespace, as `str.split` would), whether it is blank, and
    where its command word is are kept as characters arrive, so no question re-reads
    the text: the line is read in linear time, whatever it holds.
    """

    def __init__(self) -> None:
        self.chunks: list[str] = []
        self.words: list[str] = []  # the words ended so far
        self._word: list[str] = []  # the word being read, in pieces: one long word is not copied per character
        self.blank = True
        self._command_at: int | None = None  # index of the command word, once there is one

    @property
    def word(self) -> str:
        """The word being read ("" between words), its pieces joined when it is asked for."""
        if len(self._word) > 1:
            self._word[:] = ["".join(self._word)]
        return self._word[0] if self._word else ""

    def add(self, chunk: str) -> None:
        self.chunks.append(chunk)
        for ch in chunk:
            if ch.isspace():
                if self._word:
                    self.words.append(self.word)
                    self._word.clear()
            else:
                self._word.append(ch)
                self.blank = False

    def last_chunk(self) -> str:
        return self.chunks[-1] if self.chunks else ""

    def last_word(self) -> str:
        return self.word or (self.words[-1] if self.words else "")

    def ends_with(self, suffix: str) -> bool:
        return "".join(self.chunks[-len(suffix):]).endswith(suffix)

    def no_command_yet(self, drop_last: bool = False) -> bool:
        """No command word among its words (only reserved words, assignments, executors whose command is to come),
        the last one left out."""
        count = len(self.words) + (1 if self._word else 0) - (1 if drop_last else 0)
        at = self._command_at
        if at is None:  # looked for only while there is none; such a part ends at the next `(` anyway
            runs = _runs(self.words + ([self.word] if self._word else []))[0]
            at = runs[0].at if runs and not runs[0].waiting else None  # `time (`: time's command is to come
            if at is not None and at < len(self.words):  # an ended word stays the command word
                self._command_at = at
        return at is None or at >= count


def _line_parts(cmd: str) -> list[tuple[str, str, str, str]]:
    """The line as (kind, text, operator before, operator after) parts, in order: the one reading of it.

    kind "cmd" is a simple command; "(" / ")" a subshell bracket and "{" / "}" a brace
    group, both only where a command word stands. Quotes, backticks, `$( ... )` and
    the process substitutions `<( ... )`, `>( ... )` are never cut; `>&` and `&>` are
    redirections, not operators; a comment (an unquoted `#` starting a word) is dropped
    up to the end of its line. Every part carries the operator before it, a closing
    bracket too (`{ a & }`: the `&` ends `a` inside the group). Linear in the length of
    the line (_PartText), so it needs no deadline: whatever has to be decided with the
    deadline gone can still read it.
    """
    parts: list[tuple[str, str, str, str]] = []
    buf = _PartText()
    before, quote, subst, word_parens = "", "", 0, 0

    def flush(after: str) -> None:
        nonlocal buf, before
        text = "".join(buf.chunks).strip()
        if text:
            parts.append(("cmd", text, before, after))
            before = ""
        buf = _PartText()

    i = 0
    while i < len(cmd):
        ch, nxt = cmd[i], cmd[i + 1 : i + 2]
        # Whether a command word may start here: nothing but blanks read so far in this part.
        at_word = ch in "({}\n" and buf.blank
        last = buf.last_chunk()
        if ch == "\\" and quote != "'":
            buf.add(cmd[i : i + 2])
            i += 2
            continue
        if quote:
            quote = "" if ch == quote else quote
            buf.add(ch)
        elif ch in "'\"`":
            quote = ch
            buf.add(ch)
        elif subst:
            subst += {"(": 1, ")": -1}.get(ch, 0)
            buf.add(ch)
        elif ch == "#" and (not buf.chunks or buf.chunks[-1] in (" ", "\t")):  # a word starts here (not after `\ `)
            end = cmd.find("\n", i)
            i = len(cmd) if end < 0 else end
            continue
        elif ch == "(" and last in ("$", "<", ">"):  # `$( ... )`, `<( ... )`, `>( ... )`: one word whatever it holds
            subst = 1
            buf.add(ch)
        elif ch == "{" and buf.ends_with("()"):  # `f(){`: the definition's brace stands apart
            buf.add(" ")
            buf.add(ch)
        elif ch == "(" and nxt == "(" and buf.last_word() == "for" and buf.no_command_yet(drop_last=True):
            end = _closing_paren(cmd, i)  # `for (( ... ))`: the C-style header stays one part, `;` and all
            buf.add(cmd[i:end])
            i = end
            continue
        elif ch == "(" and nxt == "(" and buf.no_command_yet():
            if not buf.blank:
                flush("")  # `if ((N++))`: the keyword stands apart from the arithmetic command
            end = _closing_paren(cmd, i)  # `(( ... ))` runs in this shell: one command
            buf.add(cmd[i:end])
            i = end
            continue
        elif ch in "({" and at_word and (ch == "(" or not nxt or nxt.isspace()):
            parts.append((ch, ch, before, ""))
            before, buf = "", _PartText()
        elif ch == "(" and (not buf.chunks or last.isspace()) and buf.no_command_yet():
            ahead = before  # `then (`, `time (`, `! (`: a subshell where the command word stands
            flush("")
            parts.append((ch, ch, ahead, ""))
            before, buf = "", _PartText()
        elif ch == "(":  # not where a command word stands (`f(`, `echo (`)
            word_parens += 1
            buf.add(ch)
        elif ch == ")" and word_parens:
            word_parens -= 1
            buf.add(ch)
        elif ch == ")" or (ch == "}" and at_word and (not nxt or nxt.isspace() or nxt in ";&|)")):
            flush(ch)
            parts.append((ch, ch, before, ""))
            before = ""
        elif ch == "&" and (nxt == ">" or (last and last in "<>")):
            buf.add(ch)
        elif ch == "|" and last == ">":  # `>|` forces the redirection, it is no pipe
            buf.add(ch)
        elif ch == "\n" and before in ("&&", "||", "|") and at_word:
            pass  # `a ||` then a newline: the next line is still that operator's right side
        elif ch in ";\n&|":
            op = cmd[i : i + 2] if cmd[i : i + 2] in ("&&", "||") else ch
            flush(op)
            before = op
            i += len(op)
            continue
        else:
            buf.add(ch)
        i += 1
    flush("")
    return parts


def _structure(tokens: list[str], raw: list[str], stack: list, names: _Names) -> tuple[list[str], bool]:
    """Pair the compound-syntax words heading a command on `stack`: (the command left, paired so far).

    Only unquoted words count (`raw` is the command as written). The header of a
    for/select loop is no command (its variable becomes unknown); after `case WORD in`
    and at each `pattern)` the command that follows is read.
    """
    paired, n = True, 0
    while n < len(tokens):
        tok = tokens[n]
        if n >= len(raw) or raw[n] != tok:
            break  # quoted, or past what can be lined up with the text: an ordinary word
        if tok in _BODY_OPENERS:
            stack.append(("body", _BODY_OPENERS[tok]))
            if tok in ("for", "select"):
                if n + 1 < len(tokens):
                    names.forget(tokens[n + 1], _WHY_LOOP_NOT_UNROLLED)
                return [], paired
            if tok == "case":
                if "in" not in tokens[n:]:
                    return [], paired
                n = tokens.index("in", n)
        elif tok in _BODY_MIDDLES:
            paired = paired and bool(stack) and stack[-1][:2] == ("body", _BODY_MIDDLES[tok])
        elif tok in _BODY_CLOSERS or tok == "}":
            if stack and stack[-1][:2] == ("body", _BODY_CLOSERS.get(tok, "{")):
                stack.pop()
            else:
                paired = False
        elif tok == "{":
            stack.append(("body", "{"))
        elif tok == "function":
            n += 1  # and its name
        elif n + 1 < len(tokens) and tokens[n + 1] == "()" and raw[n + 1 : n + 2] == ["()"]:
            n += 1  # `f () { ...` defines f
        elif not (tok == "!" or tok.endswith("()") or (stack and stack[-1] == ("body", "case") and tok.endswith(")"))):
            break
        n += 1
    return tokens[n:], paired


def _track_unresolved(unresolved: str, raw: str) -> str:
    """The runtime-only token a directory rests on after moving to `raw` ("" when none).

    A variable or substitution makes it unknowable; a relative step keeps whatever
    was unknown before; an absolute path starts over from known ground.
    """
    if _is_indeterminate_token(raw):
        return raw
    return unresolved if _is_relative(raw) else ""


class _Place(NamedTuple):
    """Where the shell is, as far as the line tells."""

    cwd: str
    unknown: str = ""  # the runtime-only token or the reason that makes `cwd` unknown ("" when known)
    why: dict = {}  # each name in `unknown` -> why it could not be read, as it stood then


class _SimpleCommand(NamedTuple):
    """One simple command of a line, as the walk read it."""

    segment: str  # the text as written
    tokens: list[str]  # its words: known names expanded, compound keywords and redirections dropped
    cwd: str  # where it runs as far as the line tells
    unresolved: str  # what makes `cwd` unknown ("" when known)
    in_body: bool  # inside a compound structure other than a subshell
    why: dict  # runtime-only name it refers to (in its words or `unresolved`) -> why the walk cannot read it
    made: tuple = ()  # (realpath, a checkout root) made earlier in its && chain: there whenever it runs
    earlier: tuple = ()  # realpaths of everything made earlier on the line, whether it ran or not
    git_env: str = ""  # why git's repository cannot be told here: the line set GIT_DIR as a variable (table two)
    runs: tuple = ()  # what it runs (_runs), each with the environment handed down to it (_Walk.inherited)


# A redirection operator, optionally fused with its target (`2>&1`, `>/dev/null`,
# `<<<"$x"`); bare, its target is the next word.
_REDIRECTION_RE = re.compile(r"(?:\d+|&)?(?:>>?|<<<|<<-?|<>|<&|>&|>\||<)(.*)", re.S)


def _continues_operator(out: list[str]) -> bool:
    """The text so far ends inside a redirection operator (`>` of `>>`, `<` of `<<<`, `>&`, `>|`)."""
    return bool(out) and (out[-1] in "<>" or (out[-1] in "&|" and len(out) > 1 and out[-2] in "<>"))


def _space_redirections(text: str) -> str:
    """`text` with each unquoted redirection operator set apart from the word it is glued to.

    The shell ends a word at an unquoted `<` or `>`: `dir>/dev/null` is the word
    `dir` and a redirection, and so is `"dir">x`. Only a word of digits right before
    is the operator's descriptor (`2>`), and an `&` right before belongs to it
    (`&>`). Quotes, backquotes, `$( ... )` and the process substitutions `<( ... )`,
    `>( ... )` (no redirections) are left alone.
    """
    if "<" not in text and ">" not in text:
        return text
    out: list[str] = []
    word_start, quote, depth = 0, "", 0
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and quote != "'":
            out.extend(text[i : i + 2])
            i += 2
            continue
        if quote:
            quote = "" if ch == quote else quote
        elif depth:
            depth += {"(": 1, ")": -1}.get(ch, 0)
        elif ch in "'\"`":
            quote = ch
        elif ch == "(" and out and out[-1] in "$<>":
            depth = 1
        elif ch.isspace():
            word_start = len(out) + 1
        elif ch in "<>" and text[i + 1 : i + 2] != "(" and not _continues_operator(out):
            glued = "".join(out[word_start:])
            cut = len(out) - 1 if ch == ">" and glued.endswith("&") else len(out)
            if glued and not glued.isdigit() and cut > word_start:
                out.insert(cut, " ")
                word_start = cut + 1
        out.append(ch)
        i += 1
    return "".join(out)


def _drop_redirections(words: list[str], raw: list[str]) -> tuple[list[str], str]:
    """`words` without redirection operators and their targets, which are no words of the command;
    and the script a shell reading its standard input would run ("": none the line holds).

    Done before the command is read at all, wherever the redirection stands
    (`git >"/dev/null" worktree remove x` is `git worktree remove x`). Only an
    unquoted operator redirects; its target may be quoted. `raw` is the words as
    written, lined up with `words`: a word an expansion gave is no operator either.
    Standard input is a script only when descriptor 0 has one input redirection and
    it is a here-string (a heredoc is one by now: _parts_of); one from a file, a
    descriptor or another heredoc besides (zsh reads them all) is not on the line,
    and `3<<EOF` feeds descriptor 3 (design §3.5, the channels a script comes through).
    """
    if not any(w[:1] in "<>&" or w[:1].isdigit() for w in words):
        return words, ""
    kept: list[str] = []
    inputs: list[str | None] = []  # descriptor 0's input redirections in order: a here-string's text, or None
    i = 0
    while i < len(words):
        redirection = None if words[i][:2] in ("<(", ">(") else _REDIRECTION_RE.fullmatch(words[i])
        operator = words[i][: redirection.start(1)] if redirection is not None else ""
        if redirection is not None and not raw[i].startswith(operator):
            redirection = None  # the operator itself was quoted: a word, not a redirection
        if redirection is None:
            kept.append(words[i])
            i += 1
            continue
        target = redirection.group(1) or (words[i + 1] if i + 1 < len(words) else "")
        if operator.lstrip("0").startswith("<"):  # input on descriptor 0 (written as such, or by default)
            inputs.append(target if operator.endswith("<<<") else None)
        i += 1 if redirection.group(1) else 2
    return kept, (inputs[0] or "") if len(inputs) == 1 else ""


def _referenced(text: str) -> list[str]:
    """The names `text` refers to (`$W`, `${W}`), in order."""
    return [ref.group(1) or ref.group(2) for ref in _VAR_REF_RE.finditer(text)] if "$" in text else []


def _runtime_reasons(words: list[str], names: _Names) -> dict:
    """The names a command refers to without the walk knowing them, each with the reason."""
    return {name: names.explain(name) for text in words for name in _referenced(text) if names.get(name) is None}


# Literal for loops (task 8fd94cd7, ruling D5; the before/after split settled after
# review 1): `for w in a b c; do ...; done` with a word list of at most
# _UNROLL_VALUES bare literals (nothing the shell would expand: `$`, backquotes,
# globs, braces, `~`, quotes) is read once per value, the variable holding that
# value, as if the body had been written out by hand for each one.
#   - Inside the body that reading is always safe, whatever the loop follows (&&,
#     ||, a pipe) and wherever it sits (if/while/case, a function, a subshell): a
#     loop that does not run does not run its body either. Names in the body follow
#     the rules of the line, directories those of a compound structure; an
#     assigning builtin there (read, mapfile, printf -v, let, eval, source, declare,
#     typeset, local, export, readonly) forgets what it may assign.
#   - After the loop the variable, and whatever the body assigned, hold their last
#     values only when the loop certainly ran to its end at the level of that later
#     use: it starts a list (not after &&, || or a pipe, a newline after the
#     operator included), runs in no pipeline or background, sits in no
#     if/while/case/brace/function body, and its body has no break, continue,
#     return or exit. Otherwise they are unknown from there on.
# A word list longer than that, or one the shell would expand, is not unrolled:
# the variable is unknown inside and after. So is a loop whose unrolled text would
# pass _UNROLL_PARTS parts.
_UNROLL_VALUES = 32
_UNROLL_PARTS = 512
_LOOP_OPENERS = frozenset({"for", "while", "until", "select"})
_HEAD_KEYWORDS = frozenset({"do", "then", "else", "elif", "!"})
_EARLY_EXITS = frozenset({"break", "continue", "return", "exit"})
_LITERAL_WORD_RE = re.compile(r"[^$`*?\[\]{}~'\"\\]+")
# Compound syntax that may stand before a loop header in one part: `do for`, `then for`,
# `{ for`, `f() { for`, `function f { for`.
_FOR_HEADER_RE = re.compile(
    r"((?:(?:do|then|else|elif|!|\{|[A-Za-z_][\w-]*\s*\(\)|function\s+[A-Za-z_][\w-]*)\s+)+)(for\s.*)", re.S)


def _split_loop_headers(parts: list[tuple[str, str, str, str]]) -> list[tuple[str, str, str, str]]:
    """`do for b in ...` becomes `do` and `for b in ...`, so a loop header heads its own part."""
    out = []
    for part in parts:
        kind, text, before, after = part
        header = _FOR_HEADER_RE.fullmatch(text) if kind == "cmd" else None
        if header is None:
            out.append(part)
        else:
            out.append(("cmd", header.group(1).strip(), before, ";"))
            out.append(("cmd", header.group(2), ";", after))
    return out


def _loop_end(parts: list[tuple[str, str, str, str]], start: int) -> int | None:
    """Index of the `done` closing the loop whose header is `parts[start]`; None when it does not close."""
    depth = 0
    for index in range(start, len(parts)):
        kind, text, _before, _after = parts[index]
        if kind != "cmd":
            continue
        for word in _raw_words(text):
            if word in _LOOP_OPENERS:
                depth += 1
            elif word == "done":
                depth -= 1
                if depth == 0:
                    return index
            elif word not in _HEAD_KEYWORDS:
                break
    return None


_UNROLLED_LOOP, _EARLY_EXIT_LOOP = "unrolled", "unrolled, may stop early"
_C_STYLE_FOR_RE = re.compile(r"for\s*\(\(")


def _untracked(frame: tuple) -> bool:
    """A compound frame whose assignments are not taken as values: every body but a plain unrolled loop."""
    return frame[0] == "body" and (len(frame) == 2 or frame[2] == _EARLY_EXIT_LOOP)


class _Shell(NamedTuple):
    """What the walk knows of the shell at one point (_Walk._save): what a subshell is entered with, and what the
    line returns to once code that ran in a subshell of its own is over."""

    place: _Place
    names: _Names
    pending: frozenset
    conditional: str
    made: tuple


def _same(one: _Shell, other: _Shell) -> bool:
    """Returning to either leaves the shell the same (made aside: a list after `&` starts with nothing made)."""
    return one is other or (one.place == other.place and one.names.known == other.names.known
                            and one.names.why == other.names.why and one.pending == other.pending
                            and one.conditional == other.conditional)


class _Level:
    """Where the current and-or list, pipeline and pipeline element of one nesting level began (_Walk._join)."""

    __slots__ = ("list", "pipeline", "element", "piped")

    def __init__(self, start: _Shell):
        self.list = self.pipeline = self.element = start
        self.piped = False  # the current pipeline has more than one element


_JOINED = "\0"  # the operator of a part that joined the line already: a group's first command, a loop's next round
_LIST_STARTS = frozenset({"", ";", "\n", "&"})


class _Walk:
    """The state of one walk over a command line in one dialect, and the simple commands it found."""

    def __init__(self, place: _Place, depth: int = 0, in_body: bool = False, dialect: _Dialect = _BASH,
                 names: _Names | None = None, substituted: int = 0):
        self.place, self.names, self.pending = place, names or _Names(), set()
        self.depth = depth  # how deep in shell lines executors hand over (_runs) this one is
        self.substituted = substituted  # how deep in command substitutions (_substitutions) it is
        self.in_body = in_body  # handed over by a command inside a compound structure
        self.dialect = dialect  # the shell this walk reads the line as (design §3.5, the two readings)
        self.dialectal = False  # it met a word or operator another dialect reads otherwise
        self.stack: list = []
        self.paired = True
        self.commands: list[_SimpleCommand] = []
        self.carried = ""
        self.parts_left = _UNROLL_PARTS
        self.conditional = ""  # why the place holds only for the rest of its && chain ("" when beyond it too)
        self.sure = True  # the command at hand runs for sure once the line gets there
        self.succeeds = False  # the command before it succeeds for sure
        self.leads = True  # the command at hand starts a list: not after &&, || or a pipe
        self.certain = True  # whenever a later command of its chain runs, it ran: not after ||
        self.chained = False  # it runs only once the && chain before it succeeded: what it assigns holds there
        self.made: list[tuple[str, bool]] = []  # what the current && chain has made (_made_by)
        self.earlier: list[str] = []  # everything the line has made so far, sure or not
        self.git_env = ""  # why git's repository is unknown in a line handed over (_git_env of the line)
        self.inherited: tuple = ()  # assignments exported to this line by the commands that handed it over
        self.levels = [_Level(self._save())]  # one per nesting level of the stack (_nest)

    def walk(self, parts: list[tuple[str, str, str, str]]) -> None:
        index = 0
        while index < len(parts):
            _within_budget("读命令行")
            end = self._unroll_at(parts, index)
            if end is None:
                self.step(parts[index])
                index += 1
            else:
                index = end + 1

    def _loop_values(self, parts, index) -> tuple[str, list[str], int] | None:
        """(variable, words, index of its done) when `parts[index]` heads a literal loop to unroll."""
        kind, text, _before, _after = parts[index]
        raw = _raw_words(text) if kind == "cmd" else []
        if len(raw) < 4 or raw[0] != "for" or raw[2] != "in":
            return None
        name, words = raw[1], raw[3:]
        if not _ASSIGNMENT_RE.fullmatch(name + "=") or len(words) > _UNROLL_VALUES \
                or not all(_LITERAL_WORD_RE.fullmatch(word) for word in words):
            return None
        end = _loop_end(parts, index)
        if end is None or (end - index) * len(words) > self.parts_left:
            return None
        return name, words, end

    @staticmethod
    def _leaves_early(parts, index, end) -> bool:
        """A body that runs break, continue, return or exit (_reads: command words, and those of the lines it
        hands over): a round may stop before its end."""
        return any(words[run.at] in _EARLY_EXITS
                   for words, runs in _reads_parts(parts[index + 1 : end]) for run in runs)

    def _unroll_at(self, parts, index) -> int | None:
        """Unroll the loop headed by `parts[index]` and return its done's index; None when it is not unrolled.

        The loop joins the line once, by the operator before it. Its variable, and whatever the body assigned,
        keep their last values after it only when it certainly ran every round to its end at the level the
        walk is at: it starts a list (_join), sits in no structure whose assignments are untracked, and its
        body cannot stop a round early. A pipe or `&` after its done is _join's: what ran there is undone.
        """
        loop = self._loop_values(parts, index)
        if loop is None:
            return None
        name, words, end = loop
        self.parts_left -= (end - index) * len(words)
        known_before = dict(self.names.known)
        frame = ("body", "loop", _EARLY_EXIT_LOOP if self._leaves_early(parts, index, end) else _UNROLLED_LOOP)
        kind, text, before, after = parts[index]
        leads = True
        for round_, word in enumerate(words):
            self.step((kind, text, before if round_ == 0 else _JOINED, after))
            leads = self.leads if round_ == 0 else leads
            self.stack[-1] = frame
            self.names.set(name, word)
            self.walk(parts[index + 1 : end + 1])
        if not (leads and frame[2] == _UNROLLED_LOOP and not any(_untracked(f) for f in self.stack)):
            changed = {n for n, v in self.names.known.items() if known_before.get(n) != v}
            for left in changed | {name}:
                self.names.forget(left, _WHY_LOOP_MAY_NOT_RUN)
        return end

    def step(self, part: tuple[str, str, str, str]) -> None:
        kind, text, before, _after = part
        before, self.carried = before or self.carried, ""
        if kind == "(":  # joins the line here; its first command continues from where it stands (_JOINED)
            self._join(before)
            self.stack.append(("(", self._save()))
            self.pending = set()  # an outer && change is not carried in: design §5 residual risk 11
            self.carried = _JOINED
        elif kind == ")":
            self._end(before)
            if self.stack and self.stack[-1][0] == "(":
                saved, inner = self.stack.pop()[1], self.names
                self._restore(saved)
                self.names.leave_subshell(inner)
                self.succeeds = False  # what the subshell's status is, the walk does not know
            elif not (self.stack and self.stack[-1] == ("body", "case")):  # else the `)` ending a case pattern
                self.paired = False
        elif kind == "{":
            self._join(before)
            _structure([kind], [kind], self.stack, self.names)
            self.carried = _JOINED
        elif kind == "}":
            self._end(before)
            _words, ok = _structure([kind], [kind], self.stack, self.names)
            self.paired = self.paired and ok
        else:
            self._command(text, before)
        self._nest()

    def _with_pwd(self, text: str) -> "_Names":
        """The names to expand `text` with: `$PWD` is the directory the walk is in, when it knows it.

        Only then, and only while nothing on the line may have set PWD itself: after a
        cd to a runtime value `$PWD` is a runtime value too.
        """
        if "PWD" not in text or self.place.unknown or self.names.touched("PWD"):
            return self.names
        names = self.names.copy()
        names.set("PWD", self.place.cwd)
        return names

    # The operator table (design §3.5 table one): _join is the one place an operator is read. Whether a cd moves
    # the shell, what the && chain has made, whether an assignment holds and whether a loop ran to its end all
    # come from the state it leaves: a pipeline element or a background job runs in a subshell of its own,
    # undone by returning to the state it started from (_leave) once the operator after it is read.
    def _save(self) -> _Shell:
        return _Shell(self.place, self.names.copy(), frozenset(self.pending), self.conditional, tuple(self.made))

    def _restore(self, saved: _Shell) -> None:
        self.place, self.names, self.conditional = saved.place, saved.names.copy(), saved.conditional
        self.pending, self.made = set(saved.pending), list(saved.made)

    def _nest(self) -> None:
        """One level of list marks per nesting level of the stack; one opened here starts where the walk is."""
        del self.levels[len(self.stack) + 1:]
        while len(self.levels) <= len(self.stack):
            self.levels.append(_Level(self._save()))

    def _join(self, before: str) -> None:
        """Advance by the operator before the command at hand: what ends there (_end), then what starts."""
        if before == _JOINED:
            return
        self._end(before)
        level = self.levels[-1]
        self.leads, self.certain = before in _LIST_STARTS, before != "||"
        if before == "|":  # one more element of the pipeline, in the same && chain as the first
            level.element = self._save()
            return
        if before == "&&":  # runs only after success: what the chain made and where it went hold on
            self.sure, self.chained = self.sure and self.succeeds, True
        else:  # a list starts here (`;`, a newline, after `&`), or the right side of `||`: whatever held only
            # for the chain before holds no more, and nothing it made is sure
            for name in self.pending:
                self.names.forget(name, _WHY_AFTER_AND)
            self.pending = set()
            if self.conditional:
                self._lose_place(self.conditional)
            self.made, self.sure, self.chained = [], before != "||", False
        start = self._save()
        level.pipeline = level.element = start
        if self.leads:
            level.list = start

    def _end(self, before: str) -> None:
        """What ends at the operator `before`: a pipeline element (`|`), a pipeline, a list sent to the background
        (`&`). Each that ran in a subshell of its own leaves the shell as it found it (_leave)."""
        if before == _JOINED:
            return
        level = self.levels[-1]
        if before == "|":  # an element before a pipe runs in a subshell, in every shell
            self._leave(level.element)
            level.piped = True
            return
        if before == "&":  # bash: the whole and-or list ran in the background; zsh: its last pipeline
            self.dialectal = self.dialectal or not _same(level.list, level.pipeline)
            self._leave(level.list if self.dialect.background_list else level.pipeline)
        elif level.piped:
            self._end_pipeline(level.element)
        level.piped = False

    def _end_pipeline(self, element: _Shell) -> None:
        """A pipeline of several elements is over. Its last element ran in a subshell (bash), or in this shell
        (zsh, ksh), where a place it moved to is read as unknown all the same (table one); either way the names
        it assigned are not trusted (after_detached), and what it made counts: its status is the pipeline's."""
        moved = self.place != element.place or self.conditional != element.conditional
        self.dialectal = self.dialectal or moved or self.names.swept_since(element.names) is not None
        if not self.dialect.lastpipe:
            self._leave(element, made_counts=True)
            return
        self.names, self.pending = self.names.after_detached(element.names, here=True), set(element.pending)
        if moved:
            self._lose_place(_MOVED_UNSURE)

    def _leave(self, saved: _Shell, made_counts: bool = False) -> None:
        """Back from code that ran in a subshell of its own since `saved` (a pipeline element, a background
        job): the place and the chain are as they were then; names it assigned are not trusted (design §3.2,
        after_detached); what it made counts only when its status reaches the chain (`made_counts`)."""
        made, names = self.made, self.names.after_detached(saved.names, here=False)
        self._restore(saved)
        self.names = names
        if made_counts:
            self.made = made

    def _move(self, head: str, words: list[str], at: int, in_body: bool) -> bool:
        """The place after a cd, pushd or popd (_cd_destination); whether it succeeds for sure.

        One run in a subshell of its own (a pipeline element, a background job) moves that subshell: _join
        puts the place back once it is over. A target that is not there now, or a cd that may not run, holds
        for the rest of its && chain only: commands there run only if it did (self.conditional).
        """
        if in_body or head != "cd":
            self._lose_place(_MOVED_UNSURE)
            return False
        target, doubt = _cd_destination(words, at)
        if doubt:  # why each name in it is unknown, as it stands now: a later assignment does not change that
            self._lose_place(doubt, {name: self.names.explain(name) for name in _referenced(doubt)})
            return False
        cwd = _resolve_path(target, self.place.cwd)
        unknown = _track_unresolved(self.place.unknown, target)  # a relative step from nowhere known stays so
        if unknown:
            self.place = _Place(cwd, unknown, self.place.why)
            return False
        there = _exists_now(cwd)
        self.place = _Place(cwd)
        if not (self.sure and there):
            self.conditional = self.conditional or (
                _MOVED_UNSURE if there else f"目录 {cwd} 在评估时还不存在，cd 到那里会失败，之后的目录都判不出")
        return there

    def _in_body(self) -> bool:
        """Inside a compound structure other than a subshell, here or where the line was handed over: a directory
        changed there may or may not have changed."""
        return self.in_body or any(frame[0] == "body" for frame in self.stack)

    def _command(self, text: str, before: str) -> None:
        self._join(before)
        if text.startswith("(("):  # read as it stands: its < and > are operators, not redirections
            self._substitute(text, self._in_body())
            _forget_arithmetic(text, self.names)
            return
        if _C_STYLE_FOR_RE.match(text):  # never unrolled; what its header assigns is unknown from here on
            _forget_arithmetic(text, self.names)
        words, ok, stdin, dialectal = _command_words(text, self.stack, self.names, self._with_pwd,
                                                     self.dialect.splits)
        self._nest()  # a structure it opens starts here, before it runs
        self.paired = self.paired and ok
        self.dialectal = self.dialectal or dialectal
        in_body = self._in_body()
        self._substitute(text, in_body)  # run while its words are expanded: before it
        if not words:
            return
        runs, scripts = _runs(words, stdin)
        runs = [run._replace(assigns=self.inherited + run.assigns) for run in runs]  # its environment (table two)
        names = self.names.copy()  # as they stand when it runs: what eval's line reads
        head, at, here = _command_word(words, runs)
        self.succeeds = head in _SUCCEEDING
        if head in _DIRECTORY_CHANGERS and here:
            self.succeeds = self._move(head, words, at, in_body)
        elif self._assigns_only(words, runs):
            return
        self.commands.append(_SimpleCommand(text, words, self.place.cwd, self.place.unknown, in_body,
                                            {**_runtime_reasons(words, self.names), **self.place.why},
                                            tuple(self.made), tuple(self.earlier), self._git_env(), tuple(runs)))
        if not self.place.unknown:  # what it makes where it runs; _join undoes it if its status does not count
            made = _made_by(words, self.place.cwd, runs)
            self.earlier += [path for path, _root in made]
            self.made += made
        self._hand_over(scripts, names, in_body)

    def _assigns_only(self, words: list[str], runs: list[_Run]) -> bool:
        """Note what the command assigns (_note_assignments); whether that is all it does."""
        untracked = [frame for frame in self.stack if _untracked(frame)]  # names: not in plain unrolled loops
        in_loop = any(len(frame) == 3 for frame in self.stack)
        if untracked or (in_loop and _command_name(words)[0] in _ASSIGNING_BUILTINS):
            why = _WHY_LOOP_EARLY_EXIT if untracked and all(len(f) == 3 for f in untracked) else _WHY_IN_BODY
            _forget_assigned(words, runs, self.names, why)
            return False
        only_assigns, recorded = _note_assignments(words, runs, self.names, self.certain)
        if self.chained:
            self.pending.update(recorded)
        self.succeeds = self.succeeds or only_assigns
        return only_assigns

    def _git_env(self) -> str:
        """Why git's repository cannot be told from a git command's place and options here: the line set GIT_DIR
        or GIT_COMMON_DIR as a shell variable, exported or not (table two); "" when it did not."""
        for name in _GIT_REPOSITORY_VARIABLES:
            if name in self.names.known or self.names.why.get(name, _WHY_PREFIX) != _WHY_PREFIX:
                return f"本行把 {name} 赋成了 shell 变量，导没导出、导出成什么判不出，git 用哪个仓库判不出"
        return self.git_env

    def _substitute(self, text: str, in_body: bool) -> None:
        """Walk the command and process substitutions of a part (_substitutions): each a line run in a subshell
        that sees the line's names, from where the part runs, leaving nothing behind (design §3.5)."""
        scripts = _substitutions(text)
        if scripts:
            self._hand_over(scripts, self.names.copy(), in_body)

    def _hand_over(self, scripts: list[_Script], names: _Names, in_body: bool) -> None:
        """Walk each shell line the command hands over from where it runs; its commands join the line's.

        A line run in this shell (eval) reads the names as they stood and, when it moves the place, leaves it
        unknown after; one run in a subshell (a substitution) reads them too and leaves nothing behind; one run
        in a child shell sees none of the line's names; one run later (trap) knows neither its place nor its
        names. What the chain made before it is there for it; what it makes counts for the line, never for the
        chain. One nested past the limits is not read (_levels_into).
        """
        for script in scripts:
            levels = _levels_into(script, self.depth, self.substituted)
            if levels is None:
                continue
            later = script.scope == _LATER
            start = _Place(self.place.cwd, _WHY_LATER) if later else self._place_under(script.dirs)
            sees = script.scope in (_IN_THIS_SHELL, _IN_SUBSHELL)
            inner = _Walk(start, levels[0], in_body, script.dialect or self.dialect,
                          names.copy() if sees else _Names(default=_WHY_LATER if later else _WHY_CHILD_SHELL),
                          levels[1])
            inner.made, inner.earlier, inner.parts_left = list(self.made), self.earlier, self.parts_left
            inner.git_env = self._git_env()
            inner.inherited = self.inherited + (script.assigns if script.scope == _IN_CHILD else ())
            if script.scope == _IN_THIS_SHELL:  # eval's line: what its command is run with are this shell's names,
                for word in script.assigns:  # exported in bash, not in zsh, ksh, dash (table two)
                    inner.names.forget(_ASSIGNMENT_RE.fullmatch(word).group(1), _WHY_EVAL_PREFIX)
            inner.levels = [_Level(inner._save())]
            inner.walk(_parts_of(script.text))
            self.commands += inner.commands
            self.parts_left = inner.parts_left
            self.paired = self.paired and inner.paired and not inner.stack
            self.dialectal = self.dialectal or (script.dialect is None and inner.dialectal)  # in this line's shell
            if script.scope == _IN_THIS_SHELL and (inner.place != start or inner.conditional):
                self._lose_place(_MOVED_BY_EVAL)

    def _lose_place(self, reason: str, why: dict | None = None) -> None:
        """From here on the place is unknown, for `reason` (`why`: each runtime-only name in it, and why)."""
        self.place, self.conditional = _Place(self.place.cwd, reason, why or {}), ""

    def _place_under(self, dirs: tuple) -> _Place:
        """Where a command runs once the executors it runs under have moved it into `dirs` (_Run.dirs)."""
        cwd, unknown, why = self.place
        for raw in dirs:
            unknown, cwd = _track_unresolved(unknown, raw), _resolve_path(raw, cwd)
        if unknown != self.place.unknown:
            why = {**why, **{name: self.names.explain(name) for name in _referenced(unknown)}}
        return _Place(cwd, unknown, why)


def _command_words(text: str, stack: list, names: _Names, expand=None, splits: bool = True
                   ) -> tuple[list[str], bool, str, bool]:
    """The words of one simple command: compound syntax (_structure) and redirections taken out, references
    to the names `expand(text)` gives expanded (_split_words: the bash reading, with `splits` False the zsh
    one); whether its syntax pairs up; what it reads on stdin (_drop_redirections, _here_document); whether
    bash and zsh read its words otherwise."""
    spaced = _space_redirections(text)
    known = expand(spaced) if expand else None
    written = _split_words(spaced, known, splits)
    tokens, raw = [word.value for word in written], [word.raw for word in written]
    words, ok = _structure(tokens, raw, stack, names)
    kept, stdin = _drop_redirections(words, raw[len(raw) - len(words):])
    return kept, ok, _here_document(stdin, known), any(word.dialectal for word in written)


# Heredocs (design §3.5 table four), read only here, as the shell reads them: the operators on a line take the
# lines after it as their bodies, in order, each up to the line holding only its delimiter (blanks before it
# allowed, or a `)` right after it: bash ends one there inside `$( ... )`); `EOFX`, `EOF is ...` are body. The
# rest of an operator's line is still its command; a heredoc that never ends is left as written.
_HEREDOC_RE = re.compile(r"(?<!<)<<(-?)[ \t]*(['\"]?)(\w+)\2")
_HEREDOC_END_RE = re.compile(r"[ \t]*(\w+)(?=[ \t]*$|\))")
# A heredoc handed to its command: a here-string of a word no shell syntax is in (the body hex-coded behind
# this mark and "q" for a quoted delimiter, kept as written, or "e", expanded).
_HEREDOC_MARK = "\ue000"  # private use: no whitespace, no shell syntax


def _rewrite_heredocs(cmd: str, rewrite) -> str:
    """`cmd` with each heredoc's operator replaced by `rewrite(body, quoted)`, its body and delimiter line taken
    out. Linear: each line is read once, and the line ending a heredoc is looked up, not searched for."""
    lines = cmd.split("\n")
    ends: dict[str, list[int]] = {}  # delimiter -> the lines that could end it, last first
    for index in range(len(lines) - 1, -1, -1):
        if found := _HEREDOC_END_RE.match(lines[index]):
            ends.setdefault(found.group(1), []).append(index)
    out: list[str] = []
    i = 0
    while i < len(lines):
        line, i = lines[i], i + 1
        pieces, tails, last = [], [], 0
        for operator in _HEREDOC_RE.finditer(line):
            dash, quote, delimiter = operator.groups()
            candidates = ends.get(delimiter, [])
            while candidates and candidates[-1] < i:
                candidates.pop()
            if not candidates:
                break  # it never ends: left as written, and so is the rest of its line
            end = candidates.pop()
            body = [row.lstrip("\t") if dash else row for row in lines[i:end]]
            pieces += [line[last:operator.start()], rewrite("".join(row + "\n" for row in body), bool(quote))]
            tails.append(lines[end][_HEREDOC_END_RE.match(lines[end]).end():])  # a `)` after the delimiter
            last, i = operator.end(), end + 1
        out.append("".join(pieces) + line[last:] + "".join(tails))
    return "\n".join(out)


def _heredoc_as_stdin(body: str, quoted: bool) -> str:
    return f"<<<{_HEREDOC_MARK}{'q' if quoted else 'e'}{body.encode('utf-8', 'surrogatepass').hex()}"


_HEREDOC_WORD_RE = re.compile(_HEREDOC_MARK + "([qe])([0-9a-f]*)")


def _heredoc_body(match: "re.Match | None") -> tuple[str, bool] | None:
    """(body, expanded by the line) of a heredoc handed to its command (_heredoc_as_stdin, matched by
    _HEREDOC_WORD_RE); None for no match, or one _heredoc_as_stdin did not write."""
    if match is None:
        return None
    try:
        return bytes.fromhex(match.group(2)).decode("utf-8", "surrogatepass"), match.group(1) == "e"
    except ValueError:
        return None


def _here_document(stdin: str, names: "_Names | None") -> str:
    """What a command reads from its here-string: a heredoc's body (_heredoc_as_stdin), expanded like
    double-quoted text when its delimiter was unquoted; any other here-string as it is."""
    heredoc = _heredoc_body(_HEREDOC_WORD_RE.fullmatch(stdin))
    if heredoc is None:  # not one _heredoc_as_stdin wrote: text like any other
        return stdin
    body, expanded = heredoc
    return _double_quoted(body, 0, names, closing=None)[0] if expanded else body


def _strip_heredocs(cmd: str) -> str:
    """`cmd` without its heredocs (S1's text warnings read the command line, not what it feeds a command)."""
    return _rewrite_heredocs(cmd, lambda _body, _quoted: "") if "<<" in cmd else cmd


def _parts_of(cmd: str) -> list[tuple[str, str, str, str]]:
    """The parts of a line (_line_parts): each heredoc handed to its command as what it reads on stdin, a
    backslash-newline read as the continuation it is."""
    text = _rewrite_heredocs(cmd, _heredoc_as_stdin) if "<<" in cmd else cmd
    return _split_loop_headers(_line_parts(re.sub(r"\\[ \t]*\n", " ", text)))


# The shell lines a part runs while its words are expanded (design §3.5, the channels a script comes through).
_SUBSTITUTION = "命令替换"


def _substitutions(text: str) -> list[_Script]:
    """The command substitutions (`$( ... )`, backquotes) and process substitutions (`<( ... )`, `>( ... )`) in a
    part as written, the outermost ones, in order: each a shell line run in a subshell that sees the line's names,
    before the part's command. Single quotes hide them, double quotes hide the process substitutions; a heredoc
    body handed over unquoted (_heredoc_as_stdin) is read like double-quoted text, a quoted one is data;
    `$(( ... ))` is arithmetic, only what it holds may be one. Linear."""
    found: list[str] = []
    if any(opener in text for opener in ("$(", "`", "<(", ">(", _HEREDOC_MARK)):
        _find_substitutions(text, False, found)
    return [_Script(line, (), (_SUBSTITUTION,), _IN_SUBSHELL) for line in found]


def _find_substitutions(text: str, body: bool, found: list[str]) -> None:
    """_substitutions of `text`; `body`: it is a heredoc body or arithmetic, where quotes are characters."""
    i, n, quoted = 0, len(text), False  # quoted: inside double quotes
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
        elif ch == "'" and not (quoted or body):
            end = text.find("'", i + 1)
            i = n if end < 0 else end + 1
        elif ch == '"' and not body:
            quoted, i = not quoted, i + 1
        elif text.startswith("$((", i):
            end = _closing_paren(text, i + 1)
            _find_substitutions(text[i + 3:end], True, found)
            i = end
        elif text.startswith("$(", i) or (text[i:i + 2] in ("<(", ">(") and not (quoted or body)):
            end = _closing_paren(text, i + 1)
            found.append(text[i + 2:end - 1] if text[end - 1:end] == ")" else text[i + 2:end])
            i = end
        elif ch == "`":
            end = i + 1
            while end < n and text[end] != "`":
                end += 2 if text[end] == "\\" else 1
            found.append(re.sub(r"\\([$`\\])", r"\1", text[i + 1:end]))
            i = end + 1
        elif ch == _HEREDOC_MARK and not body:
            heredoc = _heredoc_body(_HEREDOC_WORD_RE.match(text, i))
            if heredoc is not None and heredoc[1]:
                _find_substitutions(heredoc[0], True, found)
            i += 1
        else:
            i += 1


def _lexed_parts(parts: list[tuple[str, str, str, str]]):
    """The parts as written: (words, the script its stdin holds, its text) per simple command (_command_words,
    nothing expanded; an arithmetic command has no words). Linear and deadline-free: what has to be known of
    a line with the time gone (which guard it is for) is read from here."""
    stack: list = []
    names = _Names()
    for kind, text, _before, _after in parts:
        if kind in "{}":
            _structure([kind], [kind], stack, names)
        elif kind == "cmd" and text.startswith("(("):
            yield [], "", text
        elif kind == "cmd":
            words, _ok, stdin, _dialectal = _command_words(text, stack, names)
            yield words, stdin, text


def _reads(cmd: str, depth: int = 0, substituted: int = 0):
    """Each simple command of the line as written, and of every shell line it runs (_substitutions, and what
    an executor hands over), read the same way down to the limits (_levels_into): (words, its runs). Linear and
    deadline-free, like _lexed_parts."""
    return _reads_parts(_parts_of(cmd), depth, substituted)


def _reads_parts(parts: list[tuple[str, str, str, str]], depth: int = 0, substituted: int = 0):
    """_reads of parts already cut (_parts_of)."""
    for words, stdin, text in _lexed_parts(parts):
        yield from _reads_scripts(_substitutions(text), depth, substituted)  # run while its words are expanded
        runs, scripts = _runs(words, stdin)
        yield words, runs
        yield from _reads_scripts(scripts, depth, substituted)


def _reads_scripts(scripts: list[_Script], depth: int, substituted: int):
    """_reads of each shell line handed over at those levels, one level down (_levels_into)."""
    for script in scripts:
        levels = _levels_into(script, depth, substituted)
        if levels is not None:
            yield from _reads(script.text, *levels)


# What this hook run has read of its line, shared by the pre-scans, S3, S4, S5 and the watchdog (main() keeps it
# for one run; any other caller reads afresh, so nothing carries over from one call to the next).
_READ_CACHE: dict | None = None


def _cached(key: tuple, read):
    if _READ_CACHE is not None and key in _READ_CACHE:
        return _READ_CACHE[key]
    value = read()
    if _READ_CACHE is not None:
        _READ_CACHE[key] = value
    return value


def _line_reads(cmd: str) -> list:
    """_reads of the line, read once per hook run."""
    return _cached(("reads", cmd), lambda: list(_reads(cmd)))


class _Reading(NamedTuple):
    """The line read in one dialect (_readings): its simple commands in order, and whether its syntax pairs up."""

    commands: list[_SimpleCommand]
    paired: bool


def _readings(cmd: str, base_cwd: str = "") -> list[_Reading]:
    """The line read once per dialect a shell may run it in (_READINGS, design §3.5, the two readings).

    Each reading is one walk (S4 and S5 share it, so the two read a command line
    identically): same-line literals expanded, literal for loops unrolled, every
    shell line it hands over read in it, a command that only assigns variables left
    out. S4 and S5 judge each reading on its own, in its own order. A walk that met
    no word or operator another dialect reads otherwise stands for them all.
    """
    parts = _parts_of(cmd)
    readings = []
    for dialect in _READINGS:
        walk = _Walk(_Place(base_cwd), dialect=dialect)
        walk.walk(parts)
        readings.append(_Reading(walk.commands, walk.paired and not walk.stack))
        if not walk.dialectal:
            break
    return readings


def _line_readings(cmd: str, base_cwd: str) -> list[_Reading]:
    """_readings of the line, walked once per hook run."""
    return _cached(("readings", cmd, base_cwd), lambda: _readings(cmd, base_cwd))


def _raw_words(segment: str) -> list[str]:
    """The words of a command as written, quotes kept (a quoted word is never compound syntax): _split_words."""
    return [word.raw for word in _split_words(segment)]


def _expand_home(path: str) -> str:
    """`~` and `~/...` as the shell expands them; any other word unchanged (other tilde forms are runtime values)."""
    return os.path.expanduser(path) if path == "~" or path.startswith("~/") else path


def _resolve_path(raw: str, cwd: str) -> str:
    return os.path.abspath(os.path.join(cwd, _expand_home(raw)))


def _program_name(token: str) -> str:
    """Basename of a command token, Windows spellings included (`C:\\git.exe`)."""
    name = re.split(r"[\\/]", token)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def _moved_into(dirs, cwd: str) -> tuple[str, list[str]]:
    """Where a command runs once the executors it runs under (`env -C <dir>`, `sudo -D <dir>`: _Run.dirs) have
    moved it from `cwd`: (directory, their directory operands as written). Every command S4 and S5 read, git
    or rm alike, takes its directory through here."""
    for raw in dirs:
        cwd = _resolve_path(raw, cwd)
    return cwd, list(dirs)


def _rm_invocations(tokens: list[str], runs: list[_Run] | None = None) -> list[tuple[list[str], list[str], list[str]]]:
    """Every `rm ...` a token list runs (_runs), as (the directories it is moved into, flags, operands).

    Not only the command word: `sudo rm -rf x`, `... | xargs rm -rf` and
    `find <dir> -exec rm -rf {} +` all run rm, and the last two carry their targets
    outside the token list entirely - which the caller resolves conservatively
    rather than skipping.
    """
    return [(list(run.dirs), *_split_flags_operands(tokens[run.at + 1:run.end]))
            for run in (_runs(tokens)[0] if runs is None else runs) if _program_name(tokens[run.at]) == "rm"]


# git's own options before its subcommand that take the next word as their value (design §3.5 table two): the
# one list of them. -C moves the call and --git-dir names its repository; --work-tree only names the work tree
# a commit takes its files from, which neither S4 (refs, worktrees, HEAD) nor S5 (the branch a commit lands
# on) reads. The others name no place at all.
_GIT_VALUED_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env",
                                 "--attr-source", "--super-prefix"})
# Variables that point git at another repository: as a prefix to git, GIT_DIR is read like --git-dir and
# GIT_COMMON_DIR cannot be told; set as a shell variable on the line, either makes every git after it unknown.
_GIT_REPOSITORY_VARIABLES = ("GIT_DIR", "GIT_COMMON_DIR")


class _GitCall(NamedTuple):
    """One git a command runs (_git_invocations)."""

    cwd: str  # where its repository is found: S4 probes there, S5 asks which branch its HEAD is on
    args: list[str]  # its subcommand and the words after it
    dirs: list[str]  # its -C and git directory operands as written, in the order git applies them
    doubt: str = ""  # why its repository cannot be told from the line ("" when it can)


def _git_invocations(tokens: list[str], cwd: str, runs: list[_Run] | None = None) -> list[_GitCall]:
    """Every `git ...` a token list runs (_runs), placed by git's own options and the assignments it is run with.

    `git -C <dir>` and `--git-dir=` are how an agent avoids a `cd`, and probing the
    wrong repository answers a question nobody asked - measured as a full bypass of
    the branch-deletion guard. git applies every -C first, in order, then finds the
    repository a relative git directory names from there (git 2.39, measured). The
    operands come back as written, so a caller can tell a directory that only exists
    at runtime (`git -C "$W"`) from a real one.
    """
    calls: list[_GitCall] = []
    for run in _runs(tokens)[0] if runs is None else runs:
        if _program_name(tokens[run.at]) != "git":
            continue
        place, dirs = _moved_into(run.dirs, cwd)
        assigned = dict(_ASSIGNMENT_RE.fullmatch(word).group(1, 3) for word in run.assigns)
        git_dir = assigned.get("GIT_DIR")
        doubt = "前缀 GIT_COMMON_DIR 换了仓库的公共目录，git 用哪个仓库判不出" if "GIT_COMMON_DIR" in assigned else ""
        i = run.at + 1
        while i < run.end and tokens[i].startswith("-"):
            if tokens[i] in _GIT_VALUED_OPTIONS:
                option, value, i = tokens[i], (tokens[i + 1] if i + 1 < run.end else ""), i + 2
            else:
                (option, _equals, value), i = tokens[i].partition("="), i + 1
            if option == "-C":
                dirs.append(value)
                place = _resolve_path(value, place)
            elif option == "--git-dir":
                git_dir = value
        if git_dir is not None:
            dirs.append(git_dir)
            repository = _resolve_path(git_dir, place)
            if os.path.basename(repository) == ".git":
                place = os.path.dirname(repository)
            elif not _is_indeterminate_token(git_dir):
                doubt = doubt or f"git 的仓库目录 {git_dir} 不是某个 checkout 的 .git，落在哪个 checkout 判不出"
        calls.append(_GitCall(place, tokens[i:run.end], dirs, doubt))
    return calls


def _split_flags_operands(args: list[str]) -> tuple[list[str], list[str]]:
    """Split argument tokens into (flags, operands). `--` ends the flag section."""
    flags: list[str] = []
    operands: list[str] = []
    after_ddash = False
    for tok in args:
        if after_ddash:
            operands.append(tok)
        elif tok == "--":
            after_ddash = True
        elif tok.startswith("-") and len(tok) > 1:
            flags.append(tok)
        else:
            operands.append(tok)
    return flags, operands


_PLAIN_DELETE_FLAGS = frozenset({"-d", "--delete", "-q", "--quiet"})


class _BranchDeletion(NamedTuple):
    is_delete: bool
    refs: list[str]  # doomed full refnames
    unknown: list[str]  # operands only known at runtime
    verb: str  # how the message names it: 删除分支 (-d), 强删分支 (-D, -f), 删除远端跟踪分支 (-r)
    plain: bool  # a local -d/--delete with only -q besides: git itself refuses an unmerged branch


def _branch_delete_refs(args: list[str]) -> _BranchDeletion:
    """Parse `branch ...` tokens into a _BranchDeletion.

    Covers -d/-D/--delete in any order or combination with --force/-f/-q, plus
    -r/--remotes (which deletes a remote-tracking ref, equally destructible).
    """
    flags, operands = _split_flags_operands(args[1:])
    is_delete = remote = forced = False
    for flag in flags:
        if flag.startswith("--"):
            name = flag.split("=", 1)[0]
            is_delete = is_delete or name == "--delete"
            remote = remote or name == "--remotes"
            forced = forced or name == "--force"
        else:
            is_delete = is_delete or bool(set(flag[1:]) & set("dD"))
            remote = remote or "r" in flag[1:]
            forced = forced or bool(set(flag[1:]) & set("Df"))
    if not is_delete:
        return _BranchDeletion(False, [], [], "", False)
    verb = "删除远端跟踪分支" if remote else ("强删分支" if forced else "删除分支")
    plain = not (remote or forced) and all(
        f in _PLAIN_DELETE_FLAGS or (not f.startswith("--") and set(f[1:]) <= set("dq")) for f in flags
    )
    namespace = "refs/remotes/" if remote else "refs/heads/"
    refs: list[str] = []
    unknown: list[str] = []
    for op in operands:
        if _is_indeterminate_token(op):
            unknown.append(op)
        elif op.startswith("refs/"):
            refs.append(op)
        else:
            refs.append(namespace + op)
    if not refs and not unknown:
        # `... | xargs git branch -D`: the operands arrive at runtime.
        unknown.append(_NO_OPERAND)
    return _BranchDeletion(True, refs, unknown, verb, plain)


def _update_ref_delete_refs(args: list[str]) -> tuple[list[str], list[str]]:
    """`git update-ref -d <ref>` deletes a ref just as thoroughly as branch -D."""
    flags, operands = _split_flags_operands(args[1:])
    if not any(f == "-d" or f == "--delete" for f in flags):
        return [], []
    refs: list[str] = []
    unknown: list[str] = []
    for op in operands[:1]:
        if _is_indeterminate_token(op):
            unknown.append(op)
        elif op.startswith("refs/"):
            refs.append(op)
    return refs, unknown


class _PlanTimeoutError(Exception):
    """The hook's deadline passed while the command line was still being read (disk too slow, or the line huge)."""

    def __init__(self, stage: str):
        super().__init__(stage)
        self.stage = stage


def _within_budget(stage: str) -> None:
    """Before every disk access of the planning, and every so many characters read: past the hook's
    one deadline, stop where it is."""
    _note_step(stage)
    if _deadline_passed():
        raise _PlanTimeoutError(stage)


def _child_dirs(path: str) -> list[str]:
    _within_budget(f"列出目录 {path}")
    try:
        names = os.listdir(path)
    except OSError:
        return []
    children = []
    for name in names:
        _within_budget(f"检查目录 {os.path.join(path, name)}")
        if os.path.isdir(os.path.join(path, name)):
            children.append(os.path.join(path, name))
    return sorted(children)


def _rm_worktree_targets(operand: str, cwd: str) -> tuple[list[str], bool]:
    """Worktree directories a recursive `rm` operand would destroy: (directories, cannot tell).

    Covers the shapes the old regex missed: a worktree container itself, a glob
    over it, and a parent that merely contains it - each of which takes every
    worktree with it. "Cannot tell" is an operand inside a container that is only
    known at runtime.
    """
    container = _container_in(operand)
    if _is_indeterminate_token(operand):
        return [], container is not None
    if any(ch in operand for ch in "*?["):
        if container is None:
            return [], False
        import glob

        pattern = operand if os.path.isabs(operand) else os.path.join(cwd, operand)
        _within_budget(f"展开通配 {pattern}")
        matches = []
        for match in glob.iglob(_expand_home(pattern)):
            _within_budget(f"展开通配 {pattern}")
            if os.path.isdir(match):
                matches.append(match)
        return matches, False

    target = _resolve_path(operand, cwd)
    if container is not None:
        if container.end() == len(operand.replace("\\", "/").rstrip("/")):
            return _child_dirs(target), False
        _within_budget(f"检查目录 {target}")
        return ([target] if os.path.isdir(target) else []), False
    # A linked worktree anywhere on disk, recognized without spawning git: only
    # a linked worktree has `.git` as a FILE (a gitdir pointer) instead of a
    # directory. Worktrees are not always parked in a container - the real repo
    # that motivated this guard keeps one in /tmp - and a plain `rm -rf` there
    # loses uncommitted work exactly the same way.
    _within_budget(f"检查目录 {target}")
    if os.path.isfile(os.path.join(target, ".git")):
        return [target], False
    # A parent that contains a worktree container takes all of them with it.
    return [d for name in _WORKTREE_CONTAINERS for d in _child_dirs(os.path.join(target, name))], False


_NO_OPERAND = "(无操作数)"
_REWRITE_HINT = (
    "改写：用字面路径或分支名；要用变量，就在同一行先写 W=<值>，用 ; 或换行与后面的命令分开"
    "（不要放在 &&、||、管道或 if/while/case 里）；for 循环的变量放在循环体里用，"
    "要在循环之后用，就把循环写在行首或 ; 之后"
)
_CWD_HINT = "改写：用绝对路径，或写成 git -C /绝对路径 …，或 cd /绝对路径 && …（cd 本身不能带变量）"


def _call_unresolved(unresolved: str, dirs: list[str]) -> str:
    """What makes a git call's directory unknown: its line's, then each -C/--work-tree/--git-dir in turn."""
    for raw in dirs:
        unresolved = _track_unresolved(unresolved, raw)
    return unresolved


def _runtime_detail(token: str, why: dict) -> str:
    """`token（W 在 && 之后赋值…）`: each runtime-only part of a word, with why it is unknown.

    A reason that is no word (`_MOVED_UNSURE`) comes back as it is.
    """
    if token == _NO_OPERAND:
        return "没有操作数（目标来自管道或 xargs，要到运行时才有）"
    if not _is_indeterminate_token(token):
        return token
    notes = [f"{name} {why.get(name) or _WHY_NEVER_ASSIGNED}" for name in _referenced(token)]
    if "$(" in token or "`" in token:
        notes.append("命令替换的结果要到运行时才有")
    if "{}" in token:
        notes.append("{} 是 find -exec 的占位符")
    return f"{token}（{'；'.join(notes) or '值要到运行时才有'}）"


class _TeardownPlan(NamedTuple):
    teardowns: list[tuple[str, str]]  # (directory, how it is torn down)
    deletions: list[tuple[str, str, str, bool]]  # (directory it runs in, doomed refname, verb, plain -d)
    undetermined: list[tuple[str, str]]  # (reason, target): parse-level "cannot tell", each blocks
    removals: list[tuple[str, str]]  # `git worktree remove` operands as written, with the directory git runs in


# Git commands that may move or detach the HEAD a later `branch -d` is checked
# against (the D4 fast path rests on it staying put for the whole line). Not
# merge: it moves an attached HEAD's branch forward and never detaches it, so
# "merged into HEAD" still means "reachable from a ref that survives"; leaving it
# out keeps `git merge --ff-only X && git branch -d X` to git (ruling D4).
def _git_subcommand(args: list[str]) -> tuple[str, str, list[str]]:
    """(command, action word, the words after it) of a git argument list.

    The command's own options before its action word are skipped
    (`submodule -q update`, `worktree --quiet list`), so every place that asks
    "is this `worktree remove` / `submodule update`" reads the action the same way.
    For a command without action words the "action" is just its first operand.
    """
    if not args:
        return "", "", []
    i = 1
    while i < len(args) and args[i].startswith("-") and args[i] != "--":
        i += 1
    i += 1 if i < len(args) and args[i] == "--" else 0
    return args[0], (args[i] if i < len(args) else ""), args[i + 1:]


_HEAD_MOVERS = frozenset({"reset", "rebase", "bisect", "pull"})
_ANYWHERE, _IN_SUBMODULES = "anywhere", "in submodules"


def _moves_head(args: list[str]) -> str:
    """Where a git subcommand may move or detach a HEAD before a later `branch -d` runs.

    _ANYWHERE, _IN_SUBMODULES (`submodule update/foreach` detach the submodules'
    HEADs, not the one where it runs), or "" when it leaves every HEAD alone.
    """
    if not args:
        return ""
    if args[0] in ("checkout", "switch"):
        return _ANYWHERE if _is_branch_switch(args) else ""
    if args[0] == "commit":
        return _ANYWHERE if "--amend" in args[1:] else ""
    command, action, rest = _git_subcommand(args)
    if command == "worktree":
        return _ANYWHERE if action == "add" and any(a in ("--detach", "-d") for a in rest) else ""
    if command == "submodule":
        return _IN_SUBMODULES if action in ("update", "foreach") else ""
    return _ANYWHERE if command in _HEAD_MOVERS else ""


# Commands that create the directory they name: a later command run there finds
# something that is not on disk when the guard looks.
_DIRECTORY_MAKERS = frozenset({"mkdir", "mv", "cp", "ln"})
# The git commands that make a checkout root, and which of their words names it: the one list of them,
# read by the effect table (_made_by). A checkout root that is not there yet cannot carry a branch
# claim: S5's claims hang on checkout roots. Each entry: (command, action word or "" for none, options
# that take the next word as their value, which operand names the root, where it is without that one:
# "here" where the command runs, "url-name" the last name of the url it clones, "" none).
_CHECKOUT_ROOT_MAKERS = (
    ("init", "", frozenset({"-b", "--initial-branch", "--template", "--separate-git-dir", "--object-format",
                            "--ref-format"}), 0, "here"),
    ("clone", "", frozenset({"-b", "--branch", "-o", "--origin", "--depth", "--reference", "--reference-if-able",
                             "-c", "--config", "--template", "--separate-git-dir", "-u", "--upload-pack",
                             "--shallow-since", "--shallow-exclude", "-j", "--jobs", "--filter", "--server-option",
                             "--bundle-uri", "--ref-format"}), 1, "url-name"),
    ("worktree", "add", frozenset({"-b", "-B", "--reason"}), 0, ""),
)


def _checkout_roots_made(args: list[str]) -> list[str]:
    """The checkout root a git argument list makes, as written (relative to where it runs); [] for any other."""
    verb, action, rest = _git_subcommand(args)
    for maker, maker_action, takes_value, position, otherwise in _CHECKOUT_ROOT_MAKERS:
        if verb == maker and action == (maker_action or action):
            operands = _operands(rest if maker_action else args[1:], takes_value)
            if len(operands) > position:
                return [operands[position]]
            if otherwise == "url-name" and operands:
                return [operands[0].rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")]
            return ["."] if otherwise == "here" else []
    return []


def _operands(words: list[str], takes_value: frozenset) -> list[str]:
    """The operands among `words`: options skipped with the values of those in `takes_value`, all after `--`."""
    operands, i = [], 0
    while i < len(words):
        if words[i] == "--":
            return operands + words[i + 1:]
        if words[i].startswith("-") and len(words[i]) > 1:
            i += 2 if words[i] in takes_value else 1
        else:
            operands.append(words[i])
            i += 1
    return operands


def _made_by(words: list[str], cwd: str, runs: list[_Run]) -> list[tuple[str, bool]]:
    """What a command run in `cwd` makes, as (realpath, a checkout root): the effect table (design §3.5).

    mkdir makes each operand, with -p every level of it not there now; mv, cp, ln
    their target (_copied_to); a checkout root maker (_CHECKOUT_ROOT_MAKERS) its root
    and every level above it not there now. Nothing else makes anything the guards rely on.
    """
    made: list[tuple[str, bool]] = []
    for run in runs:
        name = _program_name(words[run.at])
        if name not in _DIRECTORY_MAKERS:
            continue
        place, _dirs = _moved_into(run.dirs, cwd)
        flags, operands = _split_flags_operands(words[run.at + 1:run.end])
        if name == "mkdir":
            parents = any(f == "--parents" or (not f.startswith("--") and "p" in f[1:]) for f in flags)
            made += [(level, False) for op in operands for level in _levels(_resolve_path(op, place), parents)]
        else:
            made += [(target, False) for target in _copied_to(operands, place)]
    for call in _git_invocations(words, cwd, runs):
        for root in _checkout_roots_made(call.args):
            path = _resolve_path(root, call.cwd)
            made += [(level, level == path) for level in _levels(path, True)]
    return [(_real(path), root) for path, root in made]


def _levels(path: str, above: bool) -> list[str]:
    """`path`, and with `above` every directory above it that is not there now (they get made with it)."""
    levels = [path]
    while above and not _exists_now(os.path.dirname(levels[-1])) and os.path.dirname(levels[-1]) != levels[-1]:
        levels.append(os.path.dirname(levels[-1]))
    return levels


def _copied_to(operands: list[str], cwd: str) -> list[str]:
    """What mv, cp or ln makes: into a directory that is already there, one entry per source; else the target.

    `cp a b .` puts two files into the directory it runs in and creates no directory.
    """
    if not operands:
        return []
    target = _resolve_path(operands[-1], cwd)
    if len(operands) > 1 and _exists_now(target):
        return [os.path.join(target, os.path.basename(source.rstrip("/"))) for source in operands[:-1]]
    return [target]


def _real(path: str) -> str:
    _within_budget(f"解析路径 {path}")
    return os.path.realpath(path)


def _is_under(path: str, base: str) -> bool:
    return path == base or path.startswith(base.rstrip(os.sep) + os.sep)


class _PlaceVerdict(NamedTuple):
    """How the place a git call or an rm runs in stands (_place_of): the one conclusion S4 and S5 read."""

    why: str  # what keeps it from being judged now ("" when nothing); S4 blocks on any
    made: str  # "new": not there now, made earlier in its && chain; "remade": there, made again earlier on the line
    fresh: bool  # a "new" place inside a checkout root made earlier in its && chain: nobody's claim


def _exists_now(path: str) -> bool:
    """`path` is a directory now, when the guard looks: the place model's one look at the disk."""
    _within_budget(f"检查目录 {path}")
    return os.path.isdir(path)


def _place_of(command: _SimpleCommand, cwd: str, dirs: list[str], created_counts: bool = True,
              doubt: str = "") -> _PlaceVerdict:
    """Where a git call or an rm of `command` runs, `cwd`, as the place model leaves it (design §3.5).

    Unknown on the line itself (`doubt`; the walk's place, then `-C "$W"` and the other
    directory options in `dirs`); not there now and not made in its && chain; or there
    but made again earlier on the line: what it will hold is not what the guard can
    see. A place made in its && chain is "new" (and "fresh" inside a checkout root made
    there too). `created_counts`: for rm, a directory that is there is read as it is.
    """
    line = doubt or _call_unresolved(command.unresolved, dirs)
    if line:
        return _PlaceVerdict(line, "", False)
    here = _real(cwd)
    if not _exists_now(cwd):
        made_by = [root for path, root in command.made if _is_under(here, path)]
        return _PlaceVerdict(f"目录 {cwd} 在评估时还不存在", "new" if made_by else "", any(made_by))
    if created_counts and any(_is_under(here, made) for made in command.earlier):
        return _PlaceVerdict(f"目录 {cwd} 由本行前面的命令新建", "remade", False)
    return _PlaceVerdict("", "", False)


def _git_place(command: _SimpleCommand, call: _GitCall) -> _PlaceVerdict:
    """_place_of a git call of `command`: its options (table two) and the line's git variables included."""
    return _place_of(command, call.cwd, call.dirs, doubt=call.doubt or command.git_env)


class _HeadMoves:
    """Where git commands earlier on the line may have moved or detached a HEAD (D4's fast path)."""

    def __init__(self) -> None:
        self.anywhere = False
        self.elsewhere: list[str] = []  # HEADs moved everywhere but in these directories

    def note(self, call_cwd: str, args: list[str]) -> None:
        scope = _moves_head(args)
        if scope == _ANYWHERE:
            self.anywhere = True
        elif scope == _IN_SUBMODULES:
            self.elsewhere.append(os.path.realpath(call_cwd))

    def may_have_moved(self, cwd: str) -> bool:
        _within_budget(f"检查目录 {cwd}")
        here = os.path.realpath(cwd)
        return self.anywhere or any(here != base for base in self.elsewhere)


def _is_recursive_rm(flags: list[str]) -> bool:
    return any(f == "--recursive" or (not f.startswith("--") and any(c in "rR" for c in f[1:])) for f in flags)


def _plan_teardowns(cmd: str, base_cwd: str) -> _TeardownPlan:
    """What a command line tears down, read before anything is probed.

    Planning happens before assessment for one reason that is not stylistic: the
    exclusion set for the reachability probe has to be the union of every ref the
    WHOLE line destroys. Probing one ref at a time, excluding only itself, lets
    `git branch -D worktree-x worktree-x-backup` pass because each one is still
    reachable from the other - both were then deleted and the commits orphaned
    (measured, and a regression against the pre-2026-08-14 guard).

    A target read against a directory the line does not pin down (`cd "$X" &&`,
    `git -C "$X"`) is not pinned down either: a relative worktree path, a branch
    or a ref there is "cannot tell", like an operand that only exists at runtime.
    """
    plan = _TeardownPlan([], [], [], [])
    # Backslash-newline is a continuation, not a command boundary.
    joined = re.sub(r"\\[ \t]*\n", " ", _strip_heredocs(cmd))
    # A worktree path arriving through a pipe (`... | xargs rm -rf`,
    # `find ... -exec rm -rf {} +`) is not in the token list at all, so the only
    # honest reading of "recursive rm, no resolvable target, but this line is
    # about the worktrees directory" is "cannot determine".
    mentions_worktrees = _WORKTREES_MARKER in joined.replace("\\", "/")

    # `cd x && git branch -D y` probes the repo at x, not the event cwd: the walk keeps each command's directory.
    # Each reading is planned on its own, in its own order (a HEAD moved earlier in it); the plans are one.
    for commands, paired in _line_readings(cmd, base_cwd):
        reading = _TeardownPlan([], [], [], [])
        moves = _HeadMoves()
        for command in commands:
            _plan_command(reading, command, moves, mentions_worktrees)
        if not paired and (reading.teardowns or reading.deletions or reading.removals):
            reading.undetermined.append(
                (f"拆除 worktree 或分支：{UNPAIRED}，拆除目标判不出，请写成单独一条简单命令", "unpaired"))
        for items, more in zip(plan, reading):  # what another reading planned already is planned once
            known = set(items)
            items.extend(item for item in more if item not in known)
    return plan


def _plan_command(plan: _TeardownPlan, command: _SimpleCommand, moves: "_HeadMoves", mentions_worktrees: bool
                  ) -> None:
    """What one command of a reading tears down, into `plan`; `moves`: the HEADs moved earlier in that reading."""
    try:
        if _command_name(command.tokens)[0] in _DIRECTORY_CHANGERS:
            return
        for moved, flags, operands in _rm_invocations(command.tokens, command.runs):
            if _is_recursive_rm(flags):
                cwd, dirs = _moved_into(moved, command.cwd)
                where = _place_of(command, cwd, dirs, created_counts=False).why
                _plan_rm(plan, command, cwd, where, operands, mentions_worktrees)
        for call in _git_invocations(command.tokens, command.cwd, command.runs):
            if _tears_down(call.args):
                _plan_git(plan, command, call.cwd, call.args, _git_place(command, call).why,
                          moves.may_have_moved(call.cwd))
            moves.note(call.cwd, call.args)
    except _PlanTimeoutError:
        raise
    except Exception:
        # A parser defect must not brick every Bash call, but it also must
        # not silently disarm the guard: only a segment that looks like a
        # teardown resolves to BLOCK, anything else is left alone.
        lowered = command.segment.lower()
        if _container_in(lowered) or re.search(
            r"\b(worktree\s+remove|branch\s+-{1,2}\w*d|update-ref)", lowered
        ):
            plan.undetermined.append(
                (f"解析这段命令时出错，无法确认它会删掉什么：{command.segment[:80]}", command.segment[:80])
            )


def _unknown_directory(subject: str, where: str, why: dict, consequence: str) -> str:
    return (f"{subject}：命令在哪个目录执行要到运行时才确定（{_runtime_detail(where, why)}），"
            f"{consequence}。{_CWD_HINT}")


def _plan_rm(plan: _TeardownPlan, command: _SimpleCommand, cwd: str, where: str, operands: list[str],
             mentions_worktrees: bool) -> None:
    """A recursive rm run in `cwd`: every worktree directory it takes down, or why that cannot be told.

    `where` is why `cwd` cannot be judged ("" when it can). A relative operand is
    "cannot tell" in a directory written as a variable (`env -C "$X"`, `cd "$X" &&`),
    and, in one that is not there yet or was changed inside a compound structure,
    when it names a worktree container or the line is about worktrees (below). Not
    in every case for those: a directory the line itself creates holds only what the
    line puts there, and replaying 21 days of real commands with every such rm
    blocked added hundreds of blocks on scratch directories.
    """
    via = "用 rm -rf 删除 worktree 目录"
    found = 0
    for operand in operands:
        if where and _is_relative(operand) and (_container_in(operand) or (
                _is_indeterminate_token(where) and not _is_indeterminate_token(operand))):
            plan.undetermined.append((_unknown_directory(
                via, where, command.why, f"相对路径 {operand} 解析不出指向哪里"), operand))
            found += 1
            continue
        targets, runtime = _rm_worktree_targets(operand, cwd)
        if runtime:
            plan.undetermined.append((
                f"{via}：删除目标 {_runtime_detail(operand, command.why)} 解析不出会删掉哪些 worktree。{_REWRITE_HINT}",
                operand))
            found += 1
        found += len(targets)
        plan.teardowns.extend((t, via) for t in targets)
    runtime_operands = not operands or any(_is_indeterminate_token(op) for op in operands)
    relative_unknown = bool(where) and any(_is_relative(op) for op in operands)
    if not found and (runtime_operands or relative_unknown) and mentions_worktrees:
        plan.undetermined.append((
            f"{via}：命令提到了 {_WORKTREES_MARKER}，但删除目标来自管道/find/变量或运行时才确定的目录"
            "（解析不出具体路径）", _WORKTREES_MARKER))


def _tears_down(args: list[str]) -> bool:
    """A git call S4 weighs: `worktree remove`, a branch deletion, `update-ref -d` (read without the disk)."""
    verb, action, _rest = _git_subcommand(args)
    if verb == "worktree":
        return action == "remove"
    if verb == "branch":
        return _branch_delete_refs(args).is_delete
    if verb != "update-ref":
        return False
    refs, unknown = _update_ref_delete_refs(args)
    return bool(refs or unknown)


def _plan_git(plan: _TeardownPlan, command: _SimpleCommand, call_cwd: str, args: list[str], where: str,
              head_moved: bool = False) -> None:
    """One git call: a worktree removal, a branch deletion or a ref deletion, if it is one.

    `where` is what makes the call's directory unknown ("" when known); `head_moved`
    that a git command earlier on the line may have moved a HEAD, so no plain `-d`
    after it is left to git's own check (D4's fast path stands on HEAD staying put).
    """
    if not args:
        return
    verb, action, rest = _git_subcommand(args)
    if verb == "worktree" and action == "remove":
        _flags, operands = _split_flags_operands(rest)
        runtime = [op for op in operands if _is_indeterminate_token(op)]
        if not operands or runtime:
            what = _runtime_detail(runtime[0] if runtime else _NO_OPERAND, command.why)
            plan.undetermined.append((f"删除 worktree：操作数 {what}，解析不出可用的 worktree 路径。{_REWRITE_HINT}",
                                      runtime[0] if runtime else "worktree"))
            return
        for op in operands:
            if where and _is_relative(op):
                plan.undetermined.append(
                    (_unknown_directory(f"删除 worktree {op}", where, command.why, "相对路径解析不出指向哪里"), op))
            elif not where:
                plan.removals.append((call_cwd, _expand_home(op)))  # which worktree git takes it for: teardown_guard
            elif _within_budget(f"检查目录 {op}") or os.path.isdir(_expand_home(op)):
                plan.removals.append((_expand_home(op), _expand_home(op)))  # its own repository lists it
    elif args[0] == "branch":
        deletion = _branch_delete_refs(args)
        if not deletion.is_delete:
            return
        for op in deletion.unknown:
            detail = _runtime_detail(op, command.why)
            plan.undetermined.append((f"{deletion.verb}：操作数 {detail} 解析不出确定的分支名。{_REWRITE_HINT}", op))
        _plan_ref_deletions(plan, command, call_cwd, deletion.refs, deletion.verb,
                            deletion.plain and not head_moved, where)
    elif args[0] == "update-ref":
        refs, unknown = _update_ref_delete_refs(args)
        for op in unknown:
            plan.undetermined.append(
                (f"删除引用：操作数 {_runtime_detail(op, command.why)} 解析不出确定的引用名。{_REWRITE_HINT}", op))
        _plan_ref_deletions(plan, command, call_cwd, refs, "删除引用", False, where)


def _plan_ref_deletions(plan: _TeardownPlan, command: _SimpleCommand, call_cwd: str, refs: list[str], verb: str,
                        plain: bool, where: str) -> None:
    """Refs deleted in `call_cwd`; in a directory known only at runtime, which repository's is unknown."""
    for ref in refs:
        name = ref.split("/", 2)[-1]
        if where:
            plan.undetermined.append(
                (_unknown_directory(f"{verb} {name}", where, command.why, "解析不出该去哪个仓库检查这条引用"), name))
        else:
            plan.deletions.append((call_cwd, ref, verb, plain))


# Far above any real command: the longest of 127,951 Bash commands over 21 days was
# 18,815 characters once heredocs were stripped, 99.9% under 2,500. Past it the line
# is not read at all (reading is linear, but a crafted line can still be slow).
_MAX_COMMAND_CHARS = 64 * 1024


def _planning_timeout(stage: str) -> dict:
    """The timeout block for a deadline reached while the line was still being read, saying where."""
    try:
        message = _sibling("teardown_guard.py").planning_timeout(_hook_budget(), stage)
    except Exception:  # the assessment module missing: the same block, said shorter (the watchdog's)
        message = _TIMEOUT_BLOCK_SHORT.format(stage=stage)
    # The user line names what was being made sure of: the step's object ("列出目录 <path>" -> the path).
    return {"message": message, "target": stage.split(" ", 1)[-1][-32:], "variant": "timeout"}


def _teardown_refusal(block: dict) -> tuple:
    """_block's arguments for a teardown block (a verdict of teardown_guard's shape)."""
    return block["message"], "blocked_teardown", {"target": block["target"]}, block["variant"]


def _teardown_block(block: dict) -> None:
    _block(*_teardown_refusal(block))


def _tears_down_on(cmd: str, base_cwd: str) -> bool:
    """S4 reads the line: a command on it, as written, tears a worktree or a ref down (_runs_any).

    A recursive rm, or git with a teardown subcommand; or one that might, the words
    that decide it known only at runtime. Words of other commands, quoted or not, are
    no commands: a commit message naming a branch is a message, `grep "rm"` runs grep.
    """
    return _runs_any(cmd, "S4" in _named_guards(cmd), lambda words, runs: any(
        _is_recursive_rm(flags) or any(map(_is_indeterminate_token, flags + operands))
        for _dirs, flags, operands in _rm_invocations(words, runs)) or any(
        _tears_down(call.args) or _is_indeterminate_token(call.args[0] if call.args else "")
        for call in _git_invocations(words, base_cwd, runs)))


def _commits_on(cmd: str, base_cwd: str) -> bool:
    """S5 reads the line: git commits in a command the line runs, as written, or might (_runs_any)."""
    return _runs_any(cmd, "S5" in _named_guards(cmd), lambda words, runs: any(
        call.args[:1] == ["commit"] or _is_indeterminate_token(call.args[0] if call.args else "")
        for call in _git_invocations(words, base_cwd, runs)))


def _runs_any(cmd: str, named: bool, wanted) -> bool:
    """A command the line runs (_reads: its command words and every shell line it runs) is `wanted(words, runs)`,
    or may be: an expansion at or before a command word (`$G commit`, `env A=$H git`, the line `bash -c "$CMD"`
    hands over), which the walk may expand into a command of its own (design §3.5 table four). `named`
    (_named_guards): the words such a command needs are on the line at all; without them the line is not read.
    Read as written, nothing expanded; deadline-free, so it decides the same with the time gone."""
    return named and any(
        any(map(_is_indeterminate_token, words[:max(run.at for run in runs) + 1] if runs else ()))
        or wanted(words, runs) for words, runs in _line_reads(cmd))


def _check_worktree_teardown_guard(cmd: str, base_cwd: str) -> list[str]:
    """S4 driver: plan every teardown in the command line, then have teardown_guard assess them.

    Returns advisories; blocks by exiting with code 2. A missing or failing
    assessment module blocks a teardown it was asked about: an unassessed
    teardown is the silent false allow S4 exists to prevent. From the first word
    read to the verdict, a step stuck past the deadline is answered with S4's
    timeout block by the watchdog.
    """
    if not _tears_down_on(cmd, base_cwd):
        return []  # nothing on the line can tear a worktree or a ref down
    _note_step("读命令行")
    with _WATCHDOG.at_work("S4"):
        plan = _read_teardowns(cmd, base_cwd)
        if not plan.teardowns and not plan.deletions and not plan.removals:
            return []
        return _assess_teardowns(plan)


def _read_teardowns(cmd: str, base_cwd: str) -> _TeardownPlan:
    """The line's plan; a line too long to read, read past the deadline, or with a target it cannot tell blocks."""
    if len(cmd) > _MAX_COMMAND_CHARS:
        _block(
            f"[OS BLOCK] 拒绝本次 worktree/分支拆除：这条命令长 {len(cmd)} 个字符，超过 S4 读命令行的上限 "
            f"{_MAX_COMMAND_CHARS}，判不出会删掉什么。请把拆除写成单独一条短命令，不要原样重放这条被拦的命令。",
            "blocked_teardown", {"target": "command"}, "unverified",
        )
    try:
        plan = _plan_teardowns(cmd, base_cwd)
    except _PlanTimeoutError as late:
        _teardown_block(_planning_timeout(late.stage))
    for reason, what in plan.undetermined:
        _block(
            f"[OS BLOCK] 拒绝{reason}。"
            "解析不出确定目标时一律按最坏情况处理（放行可能静默丢工作，拦下只是多一步人工确认）。"
            "不要原样重放这条被拦的命令。",
            "blocked_teardown", {"target": what}, "unverified",
        )
    return plan


def _assess_teardowns(plan: _TeardownPlan) -> list[str]:
    """teardown_guard's verdict on the plan: a block, or the advisories of a pass."""
    try:
        verdict = _sibling("teardown_guard.py").assess(
            plan.teardowns, plan.deletions, removals=plan.removals,
            git=_run_git_readonly, deadline=_hook_deadline, budget_s=_hook_budget(), note=_note_step,
        )
    except Exception as exc:  # including a module that could not load (None has no assess)
        target = (plan.teardowns[0][0] if plan.teardowns else plan.removals[0][1] if plan.removals
                  else plan.deletions[0][1])
        _block(
            f"[OS BLOCK] 拒绝本次 worktree/分支拆除：安全评估模块出错（{type(exc).__name__}），"
            "无法确认会不会丢工作。请本人在终端确认后手动操作，不要重放这条被拦的命令。",
            "blocked_teardown", {"target": target}, "unverified",
        )
    if verdict["block"]:
        _teardown_block(verdict["block"])
    return verdict["advisories"]


def _get_api_url() -> str:
    """AITEAM_API_URL, then the port file in the OS data directory, then 8000 (hook_core)."""
    core = _hook_core()
    if core is not None:
        return core._get_api_url()
    # Without hook_core nothing can be located, the API included: only an explicit
    # AITEAM_API_URL is used, and "" makes every call fail like an unreachable API.
    return os.environ.get("AITEAM_API_URL", "")


def _open_api(request, timeout: float):
    """Open a request to the API through hook_core; without the core, plain urlopen (AITEAM_API_URL only)."""
    core = _hook_core()
    return urllib.request.urlopen(request, timeout=timeout) if core is None else core.open_api(request, timeout)


def _supervisor_state_file() -> str:
    """supervisor-state.json in the OS data directory; FileNotFoundError when there is none.

    Never creates the directory: with no data directory the state reads as empty
    and saves are dropped, like any other missing file.
    """
    core = _hook_core()
    if core is None:
        raise FileNotFoundError("hook_core.py could not be loaded")
    return str(core.os_data_dir() / "supervisor-state.json")


def _is_report_data_file(file_path: str) -> bool:
    """Is ``file_path`` under the data directory's reports/ (or projects/<id>/reports/)?"""
    core = _hook_core()
    try:
        data_dir = os.path.realpath(core.os_data_dir()).replace("\\", "/").rstrip("/") + "/"
        target = os.path.realpath(os.path.expanduser(file_path)).replace("\\", "/")
    except (AttributeError, OSError, ValueError):
        return False
    if not target.startswith(data_dir):
        return False
    rest = target[len(data_dir):]
    return rest.startswith("reports/") or (rest.startswith("projects/") and "/reports/" in rest)


_API_TIMEOUT = 2


_PROJECT_ID_CACHE_TTL = 300  # 5 minutes
# cwd -> {"id", "at"}。键是 realpath(cwd)：
# 多个项目的会话在本机并行，全局单值缓存会把 A 项目的 id 借给 B（跨项目守卫据此
# 误拦）；/tmp 与 /private/tmp 这类同一目录的两种写法则应当命中同一条。
_PROJECT_CACHE_KEY = "project_id_by_cwd"
# 24h 没被刷新的 cwd 条目在下次写入时剪掉，state 文件不随访问过的目录无限膨胀。
_PROJECT_CACHE_PRUNE_TTL = 24 * 3600


def _resolve_project_id(
    state: dict | None = None,
    cwd: str | None = None,
    *,
    http: dict | None = None,
) -> str | None:
    """Resolve the project for `cwd` via the OS API, cached per cwd for 5 minutes.

    The cache lives in `state`, the same dict main() loads once and saves once.
    It used to be written through a second load/save of its own, which main()
    then overwrote with its older copy - so from 2026-04 on the cache never
    survived a single call and every Pre/Post paid a synchronous resolve.

    "No project here" ("") is cached as well: an unregistered directory would
    otherwise pay the round trip on every call. It goes stale the moment the
    directory is registered, which only delays an advisory by up to 5 minutes.

    `http` is main()'s per-invocation memo: an answer the API gave during this
    call (or its failure) is reused, never asked for twice. A failed request
    caches nothing and falls back to the stale entry. Without a `state`
    (standalone callers) the cache is only read.
    """
    if state is None:
        state = _load_supervisor_state()
    cwd = cwd or os.getcwd()
    key = os.path.realpath(cwd)
    by_cwd = state.get(_PROJECT_CACHE_KEY)
    if not isinstance(by_cwd, dict):
        by_cwd = {}
    entry = by_cwd.get(key)
    cached_id = entry.get("id") if isinstance(entry, dict) else None
    memo_key = ("resolve", key)
    if http is not None and memo_key in http:
        answered = http[memo_key]  # None: this call's request already failed
        return (answered if answered is not None else cached_id) or None
    now = time.time()
    if isinstance(entry, dict) and 0 <= now - entry.get("at", 0) < _PROJECT_ID_CACHE_TTL:
        return cached_id or None

    api_url = _get_api_url()
    try:
        req = urllib.request.Request(
            f"{api_url}/api/context/resolve",
            data=json.dumps({"cwd": cwd, "auto_create": False}).encode(),  # 归属铁律：绝不自动立项
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with _open_api(req, _API_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        project_id = data.get("project_id") or (data.get("project") or {}).get("id") or ""
    except Exception:
        if http is not None:
            http[memo_key] = None
        return cached_id or None
    if http is not None:
        http[memo_key] = project_id

    for k in list(by_cwd.keys()):
        e = by_cwd.get(k)
        if not isinstance(e, dict) or now - e.get("at", 0) > _PROJECT_CACHE_PRUNE_TTL:
            by_cwd.pop(k, None)
    by_cwd[key] = {"id": project_id, "at": now}
    state[_PROJECT_CACHE_KEY] = by_cwd
    # 旧的全局单值缓存键（从未生效过，且会跨项目串用），换成按 cwd 分键后就地清掉。
    state.pop("cached_project_id", None)
    state.pop("cached_project_id_at", None)
    return project_id or None


def _get_json_once(api_url: str, path: str, project_id: str | None, http: dict | None):
    """GET `api_url + path` (X-Project-Id when known) at most once per hook call.

    `http` is the per-invocation memo main() threads through every advisory
    check. A failure is remembered and re-raised as well: an API that just timed
    out once is not asked the same question again two checks later.
    """
    key = (api_url + path, project_id or "")
    if http is not None and key in http:
        ok, value = http[key]
        if ok:
            return value
        raise value
    headers: dict[str, str] = {}
    if project_id:
        headers["X-Project-Id"] = project_id
    req = urllib.request.Request(f"{api_url}{path}", method="GET", headers=headers)
    try:
        with _open_api(req, _API_TIMEOUT) as resp:
            value = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        if http is not None:
            http[key] = (False, exc)
        raise
    if http is not None:
        http[key] = (True, value)
    return value


def _get_data_list(api_url: str, path: str, project_id: str | None, http: dict | None) -> list:
    """The "data" list of a memoised GET (see _get_json_once)."""
    return _get_json_once(api_url, path, project_id, http).get("data", [])


def _read_state_file() -> dict | None:
    """Parsed state file; {} when absent, None when present but unreadable."""
    return _read_state_snapshot()[0]


def _file_identity(st: os.stat_result) -> tuple[int, int, int]:
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _read_state_snapshot() -> tuple[dict | None, tuple[int, int, int] | None]:
    """(parsed state, identity of the very file that was parsed).

    State as in _read_state_file. The identity comes from fstat on the open
    file, so it describes what was parsed even if the path is replaced right
    after; None when there was no file (or nothing usable was read).
    """
    try:
        f = open(_supervisor_state_file(), encoding="utf-8")
    except FileNotFoundError:
        return {}, None
    except OSError:
        return None, None
    with f:
        try:
            identity = _file_identity(os.fstat(f.fileno()))
            data = json.load(f)
        except (json.JSONDecodeError, OSError, UnicodeDecodeError):
            return None, None
    return (data if isinstance(data, dict) else None), identity


def _load_supervisor_state() -> dict:
    """Load supervisor state file; return default value if missing or corrupted."""
    return _read_state_file() or {}


# ── supervisor-state.json 的并发写 ─────────────────────────────────────────────
#
# 这个文件是全机共享的：所有会话、所有子 agent 的 PreToolUse 都在读改写它。
# 旧写法是 open("w") 截断后再写，别的进程恰好在这一瞬间
# 读到空文件或半截 JSON，就当成 {}，然后把"空状态 + 自己这一次的改动"整份写回——
# 计数器归零，会话节流桶和当时还存在这里的 S5 分支认领整批消失（并发实测：读侧
# 大量见到半截文件，预置的 S5 认领被清空，计数器终值远低于调用次数）。S5 认领如今
# 存在 branch_claim.py 自己的状态文件里，不再经过这里的合并。
#
# 现在三层：
#   1. 原子替换：写到同目录临时文件再 os.replace，读者只可能看到旧的或新的整份。
#   2. 保存时三方合并：load 时留一份 base，保存前一刻重读磁盘上的当前内容，
#      只把"本次调用相对 base 改了的键"合进去。读改写窗口里夹着 HTTP（慢时数秒），
#      整份覆盖会把这段时间里别的会话写下的会话节流记录一起冲掉。
#   3. 替换前核对：合并结果写进临时文件后，os.replace 之前再 stat 一次，文件已不是
#      刚才读的那份（inode/mtime/size 变了）就放弃这次写，随机退避后重读重合并。
#      只靠第 2 层时"重读 → 替换"的窗口是整段解析 + 合并 + 序列化（空闲约 1.6ms，
#      12 路并发争 CPU 时更长），实测计数增量丢了约一半；核对把窗口压到 stat 与
#      rename 两个系统调用之间。_SAVE_ATTEMPTS 次都没抢到就放弃本次改动：丢的只是
#      自己这一次的增量，强行写反而会冲掉刚抢到的那几方。
#
# 刻意不加文件锁：运行期新造文件锁被裁定禁止。第 3 层是乐观重试，不留任何锁文件、
# 进程死了也没有东西要清。代价是极端并发下仍会丢少量更新（stat 与 rename 之间的一瞬、
# 或重试用尽）。丢的只是一条会话节流记录（最多让一条提醒多出一次）。
# 这里的状态里没有计数器：按调用次数取模的提醒已全部退役，它们的全局计数器正是
# 多会话串计的来源，所以合并也不再为 int 做增量叠加。
_SAVE_ATTEMPTS = 12
_SAVE_BACKOFF_S = 0.002  # 第 n 次重试前随机退避 0 ~ n * 此值


def _merge_state(base: object, mine: object, theirs: object) -> object:
    """Three-way merge of one state value: this call's edits (base -> mine) onto theirs.

    - dict: recurse per key; keys this call did not touch keep theirs; a key this
      call deleted is dropped only if nobody else changed it meanwhile.
    - anything else this call changed: this call's value wins.
    """
    if isinstance(mine, dict):
        if not isinstance(theirs, dict):
            # A copy: a save may merge the same `mine` again on retry.
            return copy.deepcopy(mine)
        b = base if isinstance(base, dict) else {}
        out = dict(theirs)
        for key in b.keys() | mine.keys():
            if key not in mine:
                if key in out and out[key] == b.get(key):
                    out.pop(key)
                continue
            if key in b and b[key] == mine[key]:
                continue
            out[key] = _merge_state(b.get(key), mine[key], theirs.get(key))
        return out
    return mine


_ANY_FILE = object()


def _path_identity(path: str) -> tuple[int, int, int] | None:
    try:
        return _file_identity(os.stat(path))
    except FileNotFoundError:
        return None


def _atomic_write_json(path: str, data: dict, expect: object = _ANY_FILE) -> bool:
    """Write to a sibling temp file, then os.replace: readers see old or new, never half.

    With `expect` (an identity from _read_state_snapshot, None meaning "no file
    yet"), the replace happens only if the file at `path` is still that one;
    otherwise nothing is written and False comes back so the caller can merge
    again. The temp file sits in the same directory (os.replace must not cross
    filesystems) under a pid + monotonic-ns name opened with O_EXCL, so two
    writers can never share one.
    """
    tmp = f"{path}.{os.getpid()}.{time.monotonic_ns()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        if expect is not _ANY_FILE and _path_identity(path) != expect:
            os.unlink(tmp)
            return False
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return True


def _save_supervisor_state(state: dict, base: dict | None = None) -> None:
    """Save supervisor state atomically.

    With `base` (the state as loaded at the start of this call), only this
    call's edits are merged onto whatever is on disk at save time, re-merged if
    another save lands first, and dropped if that keeps happening - see the
    block comment above. Without it, or when the file on disk is unreadable,
    the whole dict is written as is.
    """
    try:
        path = _supervisor_state_file()
        if base is None:
            _atomic_write_json(path, state)
            return
        for attempt in range(_SAVE_ATTEMPTS):
            if attempt:
                time.sleep(random.uniform(0, _SAVE_BACKOFF_S * attempt))
            theirs, identity = _read_state_snapshot()
            if theirs is None:
                _atomic_write_json(path, state)
                return
            merged = _merge_state(base, state, theirs)
            if _atomic_write_json(path, merged, identity):
                return
        # Every attempt lost the race: drop this call's edits rather than
        # overwrite whatever the winners just wrote.
    except (OSError, TypeError, ValueError):
        pass


# 催办类提醒的会话级节流子桶（supervisor-state.json 是跨会话全局文件；催办计数/
# 已展示标记必须按 session 隔离，否则"每会话最多 N 次"无从谈起）。24h 未触及的
# 会话桶自动剪枝，避免全局 state 文件随会话数无限膨胀。
_SESSION_BUCKET_TTL = 24 * 3600


def _session_bucket(state: dict, session_id: str) -> dict:
    """Return (lazily create) the per-session throttle sub-dict for catch-up reminders."""
    sid = _safe_session_id(session_id) or "unknown"
    buckets = state.get("session_scoped")
    if not isinstance(buckets, dict):
        buckets = {}
        state["session_scoped"] = buckets
    now = time.time()
    # Prune stale session buckets so the global state file stays bounded.
    for key in list(buckets.keys()):
        b = buckets.get(key)
        if not isinstance(b, dict) or (now - b.get("_ts", 0)) > _SESSION_BUCKET_TTL:
            buckets.pop(key, None)
    bucket = buckets.get(sid)
    if not isinstance(bucket, dict):
        bucket = {}
        buckets[sid] = bucket
    bucket["_ts"] = now
    return bucket


# ── S5: commit-time branch ownership ─────────────────────────────────────────
#
# Rationale (2026-07-10 incident): two CC sessions shared one checkout, one
# switched branches, and the other's commits silently landed on that branch -
# "code disappeared" until reflog recovery. The cheapest reliable moment to catch
# this is the commit itself. This file reads the command line (the same walk S4
# uses) and asks git which branch each commit lands on; whose branch that is, and
# whether its owner is still there, is branch_claim.py's (task 3adfedf9), which
# also carries the release command.
#
# The walk (_readings) gives each commit its directory, unknown after a
# change inside a compound structure or a conditional one, and unknown for the
# whole line when its brackets or keywords do not pair up. Per commit on the line,
# before anything is recorded:
#   1. a repository that cannot be judged blocks: known only at runtime (`cd "$X"`,
#      `git -C "$W"`), not there when the guard looks (a cd that will fail, so the
#      commit lands where the shell already was), or created earlier on the line.
#      Only a timeout turns into the advisory below (ruling D4, task 3adfedf9);
#   2. a checkout/switch earlier on the line (a command headed by git) blocks:
#      which branch the commit lands on is only known once the switch has happened
#      (`git checkout [<tree>] -- <paths>` restores files and does not count);
#   3. a git probe that fails, times out, or finds a detached HEAD neither blesses
#      nor blocks: the advisory says the check could not finish, nothing is recorded.
# The remaining steps (another live owner blocks, a lapsed one is taken over, my
# own claim, a branch switched under me, a first claim) are branch_claim.check.

_UNRESOLVED_REPO_BLOCK = (
    "[OS BLOCK] 目标仓库判不出，请改写成显式路径再提交：这条提交的仓库要到运行时才确定（{token}），"
    "按会话目录判断会拿错仓库，分支归属无从核对。写成 cd /绝对路径 && git commit，或 git -C /绝对路径 commit"
    "（同一行里先写 W=/绝对路径 再用 \"$W\" 也认）。不要原样重放这条被拦的命令。"
)
_SWITCH_THEN_COMMIT_BLOCK = (
    "[OS BLOCK] 请把切分支和提交拆成两条命令：这条命令在提交之前切换了分支（git checkout/switch），"
    "提交会落在哪条分支要等切换真的发生才知道，分支归属无从核对。先单独运行切分支那条，再单独提交。"
    "不要原样重放这条被拦的命令。"
)


def _is_branch_switch(args: list[str]) -> bool:
    """`git checkout`/`git switch` moving HEAD; `git checkout [<tree>] -- <paths>` only restores files."""
    if not args or args[0] not in ("checkout", "switch"):
        return False
    return args[0] == "switch" or "--" not in args[:-1]


def _commit_targets(cmd: str, base_cwd: str) -> list[dict]:
    """Every `git commit` on the line, reading by reading (_readings), each in its order: {"cwd", "unresolved",
    "after_switch"}.

    `unresolved` is why the commit's directory cannot be judged ("" when it can):
    what _place_of says keeps its place from being judged (S4's reading too);
    `after_switch` says a checkout/switch came earlier in that reading of the line.

    Both ways an agent aims a commit at a worktree other than the session cwd are
    honoured, and they compose: a leading `cd <dir> &&` chain and a per-call
    `git -C <dir>`. Why this is not a regex (2026-08-19, user-reported false block):
    the old `_GIT_COMMIT_RE` only saw `git -C <dir> commit`, so `cd /tmp/wt && git
    commit` was judged against the main checkout's HEAD and hard-blocked - the very
    isolation the guard tells you to set up. `echo "git commit"` stays a literal:
    the quoted string is one token whose program name is not `git`.
    """
    commits: list[dict] = []
    for commands, paired in _line_readings(cmd, base_cwd):
        switched = False
        for command in commands:
            head_is_git = _program_name(_command_name(command.tokens)[0]) == "git"
            for n, call in enumerate(_git_invocations(command.tokens, command.cwd, command.runs)):
                if (command.in_body or (n == 0 and head_is_git)) and _is_branch_switch(call.args):
                    switched = True  # outside compound structures only a command headed by git switches
                elif call.args and call.args[0] == "commit":
                    place = _git_place(command, call) if paired else _PlaceVerdict(UNPAIRED, "", False)
                    commits.extend(_s5_commit(place, call.cwd, switched))
    return commits


def _s5_commit(place: _PlaceVerdict, call_cwd: str, switched: bool) -> list[dict]:
    """S5's reading of where a commit lands (_place_of), as the commit dicts it checks.

    A place the line makes and reaches only through && lands the commit in the
    repository git finds from the closest directory above it that is there, unless a
    `git init` earlier in that chain made it a repository of its own: nobody can have
    claimed that one. A place that is there is judged as it stands; anything else that
    keeps the place from being judged blocks.
    """
    if place.made == "new":
        if place.fresh:
            return []
        return [{"cwd": _nearest_existing(call_cwd), "unresolved": "", "after_switch": switched}]
    unresolved = "" if place.made == "remade" else place.why
    return [{"cwd": call_cwd, "unresolved": unresolved, "after_switch": switched}]


def _nearest_existing(path: str) -> str:
    """The closest directory at or above `path` that is there now: where git starts looking for a repository."""
    while True:
        if _exists_now(path) or os.path.dirname(path) == path:
            return path
        path = os.path.dirname(path)


def _s5_unfinished(why: str) -> str:
    return _S5_UNFINISHED.format(why=why)


def _commit_branch(commit: dict) -> tuple[tuple[str, str] | None, str]:
    """((checkout root, branch), "") for a commit, or (None, why the probe could not tell)."""
    code, out = _run_git_readonly(["rev-parse", "--show-toplevel", "--abbrev-ref", "HEAD"], cwd=commit["cwd"])
    lines = [line.strip() for line in out.splitlines()] if out else []
    if code != 0 or len(lines) < 2 or not all(lines[:2]):
        return None, f"git 探测失败或超时（cwd={commit['cwd']}），请自己 git rev-parse --abbrev-ref HEAD 确认当前分支"
    if lines[1] == "HEAD":
        return None, f"{lines[0]} 处于游离 HEAD（detached），没有分支名可比对，游离态提交不属于任何分支"
    return (lines[0], lines[1]), ""


def _check_commit_branch_ownership(event_data: dict, cmd: str, base_cwd: str) -> list[str]:
    """S5 at PreToolUse: may the commits on this line land on the branches they would land on?

    Returns advisories; blocks by exiting with code 2. Self-contained like S4: no
    API call, no lock file. A step stuck past the deadline gets the watchdog's
    "could not finish" advisory, never a block.
    """
    if not _commits_on(cmd, base_cwd):
        return []  # no commit on the line: nothing for S5 to read
    _note_step("读命令行")
    with _WATCHDOG.at_work("S5"):
        return _commit_ownership(event_data, cmd, base_cwd)


def _commit_ownership(event_data: dict, cmd: str, base_cwd: str) -> list[str]:
    """S5's steps (see the rationale above)."""
    try:
        commits = _commit_targets(cmd, base_cwd)
    except _PlanTimeoutError as late:
        return [_s5_unfinished(f"读命令行超时（{late.stage}）")]
    # The stricter conclusion first, whichever reading it comes from: a repository it cannot tell, then a switch.
    token = next((commit["unresolved"] for commit in commits if commit["unresolved"]), "")
    if token:
        _block(_UNRESOLVED_REPO_BLOCK.format(token=token), "blocked_foreign_branch", {"branch": token[:20]},
               "unresolved")
    if any(commit["after_switch"] for commit in commits):
        _block(_SWITCH_THEN_COMMIT_BLOCK, "blocked_foreign_branch", {"branch": "checkout"}, "unresolved")
    warnings: list[str] = []
    targets: list[tuple[str, str]] = []
    for commit in commits:
        target, why = _commit_branch(commit)
        if target is None:
            warnings.append(_s5_unfinished(why))
        elif target not in targets:
            targets.append(target)
    if not targets:
        return warnings
    session = _safe_session_id(str(event_data.get("session_id") or "")) or "unknown"
    agent = _safe_session_id(str(event_data.get("agent_id") or ""))
    _note_step("核对分支认领（branch_claim）")
    try:
        verdict = _sibling("branch_claim.py").check(session, agent, targets, deadline=_hook_deadline)
    except Exception as exc:  # including a module that could not load (None has no check)
        return [*warnings, _s5_unfinished(f"分支认领模块出错（{type(exc).__name__}）")]
    if verdict["block"]:
        _block(verdict["block"], "blocked_foreign_branch", {"branch": verdict["branch"]})
    _BRANCH_SWITCHES.extend(verdict["switches"])
    return [*warnings, *verdict["warnings"], *map(_s5_unfinished, verdict["unfinished"])]


# ── S6: dispatch model tier gate ────────────────────────────────────────────
#
# Every dispatch carries an explicit model, and a fable dispatch carries a
# written reason. Which tier suits which work is the user's own dispatch
# policy; this gate only makes the choice visible.
#
# The trap being closed is inheritance, not a wrong default: an Agent call or a
# workflow `agent()` with no model argument does not fall back to a cheap tier,
# it runs at the CALLER's tier. Dispatched from a fable session,
# a whole fan-out of mechanical workers silently bills at fable rates, and
# nothing in the transcript says so. Only the absence of an argument is visible,
# which is why the gate is on absence rather than on any observed cost.
_MODEL_TIERS = ("fable", "opus", "sonnet", "haiku")
# Both the short aliases CC accepts ('opus') and full ids ('claude-fable-5-1',
# 'claude-haiku-4-5-20251001') must classify alike: the question is which tier
# is being dispatched, not which spelling was typed.
_TIER_ALIAS_RE = {t: re.compile(rf"^{t}|claude-{t}") for t in _MODEL_TIERS}
# Reason marker, Agent tool: first line of the prompt. Tolerant about padding
# and the full-width colon a Chinese keyboard produces by default.
_FABLE_REASON_RE = re.compile(r"\[\s*fable\s*理由\s*[:：]")
# Reason marker, workflow script: one `//` line comment per fable call.
_FABLE_REASON_COMMENT_RE = re.compile(r"//\s*fable\s*理由\s*[:：]")
_AGENT_CALL_RE = re.compile(r"\bagent\s*\(")
_MODEL_KEY_RE = re.compile(r"\bmodel\s*:")
# `{ "model": "opus" }` is legal JS, and the quoted key does not survive literal
# stripping - matched against the raw text so valid syntax is never a false block.
_QUOTED_MODEL_KEY_RE = re.compile(r"""["']model["']\s*:""")
_FABLE_VALUE_RE = re.compile(r"^\s*['\"`]?\s*(claude-)?fable", re.IGNORECASE)
# How far into a prompt the reason marker still counts as "first line": room for
# a leading blank line or a short preamble, not enough for a mention buried in
# the task body to pass as a declared reason.
_FABLE_REASON_SCAN = 300


def _model_tier(model: object) -> str:
    """Classify a raw `model` argument into a dispatch tier.

    Returns one of _MODEL_TIERS, "missing" when nothing usable was passed, or
    "other" for an id this hook does not recognise. "other" is never blocked -
    an unfamiliar id is not evidence of a violation, and a gate that blocks on
    unfamiliarity would have to be disarmed the next time a model ships.
    """
    m = str(model or "").strip().lower()
    if not m:
        return "missing"
    for tier, pattern in _TIER_ALIAS_RE.items():
        if pattern.search(m):
            return tier
    return "other"


def _has_fable_reason(prompt: object) -> bool:
    return bool(_FABLE_REASON_RE.search(str(prompt or "")[:_FABLE_REASON_SCAN]))


def _block_dispatch(message: str, why: str = "no_model") -> None:
    """S6 refusal. ``why`` names the case for the once-per-session user line."""
    variant = "" if why in ("no_model", "workflow_model") else "no_reason"
    _block(f"[OS BLOCK] {message}不要重放这条被拦的命令。", "blocked_dispatch_model", {},
           variant, key_variant=why)


def _check_agent_dispatch_model(tool_input: dict) -> list[str]:
    """S6-A: the Agent tool must name its tier out loud."""
    prompt = tool_input.get("prompt", "")
    subagent_type = str(tool_input.get("subagent_type") or "").strip().lower()

    # fork is checked first and on its own terms: it ignores the model argument
    # entirely and always inherits the parent session, so demanding a model
    # here would be asking for a value with no effect - a lie the guard would
    # then have to keep believing. What a fork actually needs is the same
    # justification a fable dispatch needs.
    if subagent_type == "fork":
        if not _has_fable_reason(prompt):
            _block_dispatch(
                "fork 派工未写理由：subagent_type='fork' 会忽略 model 参数、总是继承父会话模型"
                "（在 fable 会话里就是按 fable 派工）。若确需继承本会话上下文，"
                "请在 prompt 首行写 `[fable 理由: …]`；只是想派活就改用普通 subagent_type "
                "并显式写 model。改完再发，",
                "fork_reason",
            )
        return []

    tier = _model_tier(tool_input.get("model"))
    if tier == "missing":
        _block_dispatch(
            "派工未指定 model：不写 model 不是走默认值，而是继承当前会话模型——"
            "在 fable 会话里等于整场按 fable 派工。请按你的派工策略显式写 model；"
            "用 fable 则同时在 prompt 首行写 `[fable 理由: …]`。补上参数再发，"
        )
    if tier == "fable" and not _has_fable_reason(prompt):
        _block_dispatch(
            f"派 fable 未写理由：model='{tool_input.get('model')}' 属 fable 档。"
            "请在 prompt 首行写 `[fable 理由: …]` 说明这件事为何要用 fable，"
            "或改用其他档。改完再发，",
            "fable_reason",
        )
    if tier in ("sonnet", "haiku"):
        return [
            f"[安全] 派工档位提醒：model='{tool_input.get('model')}' 属 {tier} 档，"
            "请确认这一档符合你的派工策略再继续。"
        ]
    return []


def _strip_script_noise(script: str) -> str:
    """Blank out comments and string literals, preserving every offset.

    A workflow script carries whole prompts as string literals, and those
    prompts routinely quote the words `agent(` and `model:` - scanning raw text
    counts prose as code. Stripped characters become spaces (newlines kept) so
    offsets still map onto the original: call spans are located in this masked
    view, then the VALUE after each `model:` is read back out of the raw script,
    where it still exists. Splitting the two lookups that way is the point -
    keys are code and must not come from prose, values are string literals and
    cannot be found anywhere else.

    Deliberately not a JS parser. A template literal is masked whole, `${...}`
    included; an `agent(` call written inside an interpolation would be missed,
    which no real script does and which costs one un-gated call rather than a
    crash.
    """
    out: list[str] = []
    mode: str | None = None  # None | "line" | "block" | "'" | '"' | "`"
    i, n = 0, len(script)
    while i < n:
        ch = script[i]
        nxt = script[i + 1] if i + 1 < n else ""
        if mode is None:
            if ch == "/" and nxt == "/":
                mode, i = "line", i + 2
                out.append("  ")
            elif ch == "/" and nxt == "*":
                mode, i = "block", i + 2
                out.append("  ")
            elif ch in "'\"`":
                mode, i = ch, i + 1
                out.append(" ")
            else:
                out.append(ch)
                i += 1
            continue
        if mode == "line":
            if ch == "\n":
                mode = None
            out.append("\n" if ch == "\n" else " ")
            i += 1
            continue
        if mode == "block":
            if ch == "*" and nxt == "/":
                mode, i = None, i + 2
                out.append("  ")
                continue
            out.append("\n" if ch == "\n" else " ")
            i += 1
            continue
        # inside a string literal
        if ch == "\\" and nxt:
            out.append("  ")
            i += 2
            continue
        if ch == mode:
            mode = None
        out.append("\n" if ch == "\n" else " ")
        i += 1
    return "".join(out)


def _agent_call_spans(code: str) -> list[tuple[int, int]]:
    """Locate each `agent(` call in masked code as a (start, end) span.

    End is the matching close paren by depth counting, so nested calls in the
    arguments (`agent(build(x), {...})`) stay inside one span instead of cutting
    the options object off. An unbalanced tail (truncated script) extends to the
    end of the text rather than raising - CC rejects such a script anyway.
    """
    spans: list[tuple[int, int]] = []
    for match in _AGENT_CALL_RE.finditer(code):
        depth, i, n = 0, match.end() - 1, len(code)
        while i < n:
            if code[i] == "(":
                depth += 1
            elif code[i] == ")":
                depth -= 1
                if depth == 0:
                    break
            i += 1
        spans.append((match.start(), min(i + 1, n)))
    return spans


def _check_workflow_dispatch_model(tool_input: dict) -> list[str]:
    """S6-B: every `agent()` in an inline workflow script names its tier."""
    script = tool_input.get("script")
    if not isinstance(script, str) or not script.strip():
        return [
            "[安全] S6 无法静态检查本次 workflow：调用没带内联 script"
            "（走 scriptPath/已存工作流时读不到脚本正文）。"
            "派工纪律照旧——每个 agent() 显式写 model，fable 那处配 `// fable 理由: …`。"
        ]

    # Counted before stripping on purpose: the reason markers live in `//`
    # comments, which the mask is about to erase.
    reasons = len(_FABLE_REASON_COMMENT_RE.findall(script))
    code = _strip_script_noise(script)

    missing: list[int] = []
    fable: list[int] = []
    spans = _agent_call_spans(code)
    for idx, (start, end) in enumerate(spans, 1):
        code_slice, raw_slice = code[start:end], script[start:end]
        key_ends = [m.end() for m in _MODEL_KEY_RE.finditer(code_slice)]
        key_ends += [m.end() for m in _QUOTED_MODEL_KEY_RE.finditer(raw_slice)]
        if not key_ends:
            missing.append(idx)
        elif any(_FABLE_VALUE_RE.match(raw_slice[k:]) for k in key_ends):
            fable.append(idx)

    if missing:
        where = "、".join(str(i) for i in missing)
        _block_dispatch(
            f"workflow 脚本有 {len(missing)} 处 agent() 未写 model"
            f"（第 {where} 处，共 {len(spans)} 处调用）。不写 model 不是走默认值，"
            "而是继承当前会话模型——fable 会话里整场按 fable 价率跑。"
            "每个 agent() 须按你的派工策略显式写 model；用 fable 的那处在上一行补 "
            "`// fable 理由: …`。改完脚本再发，",
            "workflow_model",
        )
    if len(fable) > reasons:
        where = "、".join(str(i) for i in fable)
        _block_dispatch(
            f"workflow 脚本有 {len(fable)} 处 fable agent()（第 {where} 处），"
            f"却只有 {reasons} 条 `// fable 理由: …` 注释——每处 fable 调用须配一条。"
            "补齐注释，或把不必要的那几处改成其他档。改完脚本再发，",
            "workflow_reason",
        )
    if fable:
        return [
            f"[安全] 派工档位提醒：本次 workflow 有 {len(fable)} 处 fable agent()，"
            f"已配 {reasons} 条理由注释。确认每处都落在你的派工策略留给 fable 的关口上。"
        ]
    return []


def _check_dispatch_model_tier(event_data: dict) -> list[str]:
    """S6 driver: no dispatch leaves this session without naming its tier.

    Sibling of S4/S5 in kind - a PreToolUse assertion that blocks - but on the
    dispatch path rather than the git one. Two surfaces, one rule: the Agent
    tool (`model` argument, `[fable 理由: …]` in the prompt) and the Workflow
    tool (`model:` per `agent()`, one `// fable 理由: …` comment each).

    Fails open by construction. Any defect in the masking or span logic degrades
    to a "could not check" advisory, the same shape S5 uses when its git probe
    cannot run: a block must always be a positive finding, never the fallout of
    a parser bug. sys.exit(2) raises SystemExit, a BaseException, so a real
    verdict passes straight through this net.
    """
    tool_name = event_data.get("tool_name", "")
    if tool_name not in ("Agent", "Workflow"):
        return []
    tool_input = event_data.get("tool_input")
    if not isinstance(tool_input, dict):
        return []
    try:
        if tool_name == "Agent":
            return _check_agent_dispatch_model(tool_input)
        return _check_workflow_dispatch_model(tool_input)
    except Exception:
        return [
            f"[安全] S6 静态检查未能执行（解析 {tool_name} 参数时出错）。"
            "本次派工既未放行也未拦截——请自己确认显式带了 model"
            "（fable 须写理由）再继续。"
        ]


# ── S3: sensitive files in `git add` ─────────────────────────────────────────
#
# Only the path operands of a real `git add` are judged, read with the same
# lexer and executor table (_reads) S4 and S5 use. The old check matched
# substrings of the whole command line, so `.env` in a commit message, in an
# echo or grep pattern, or in `.env.example` blocked just as hard as the real
# file (measured: 27 blocks over two months, none of them a real secret; one
# of them made the agent throw away a legitimate template edit).
_S3_TEMPLATE_SUFFIXES = (".example", ".sample", ".template", ".dist")
# `.env`, `.env.local`, and globs such as `.env*`; not `.environment.ts`.
_S3_ENV_NAME_RE = re.compile(r"^\.env(?:$|[.*?\[])")
# Default ssh-keygen private key names; the `.pub` half of the pair is public.
_S3_SSH_KEY_RE = re.compile(r"^id_(?:rsa|dsa|ecdsa|ed25519)(?:_sk)?")
# `git stage` is git's built-in synonym for `git add`.
_S3_ADD_VERBS = frozenset({"add", "stage"})
# A backslash in front of a path character is a Windows separator, not a shell
# escape: nobody escapes a plain letter on purpose, and Git Bash would drop the
# backslash, which turns `.\config\.env` into an operand that names no secret.
_S3_BACKSLASH_SEPARATOR_RE = re.compile(r"\\(?=[\w.-])")


def _s3_basename(operand: str) -> str:
    return operand.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].lower()


def _s3_sensitive_kind(operand: str) -> str | None:
    """Which sensitive pattern a `git add` path operand hits, judged on its basename."""
    base = _s3_basename(operand)
    if not base or base.endswith(_S3_TEMPLATE_SUFFIXES):
        return None
    if _S3_ENV_NAME_RE.match(base):
        return ".env"
    key = _S3_SSH_KEY_RE.match(base)
    if key and not base.endswith(".pub"):
        return key.group(0)
    for suffix in (".pem", ".key"):
        if base.endswith(suffix):
            return suffix
    return None


def _s3_is_unseen(operand: str) -> bool:
    """True when the file a `git add` operand names only exists at runtime.

    Judged on the basename, like the sensitive check: `$DIR/app.py` still shows
    which file it is, `$F`, `$(cat list)` and `find`'s `{}` do not. A runtime
    name with a template suffix is a template whatever the variable holds.
    """
    if operand == _S3_LIST_OPERAND:
        return True
    base = _s3_basename(operand)
    if base.endswith(_S3_TEMPLATE_SUFFIXES):
        return False
    return _is_indeterminate_token(base) or base.endswith(")")


# Stands for the paths a `git add` reads from stdin (`xargs git add`) or from a
# list file (`--pathspec-from-file`): real operands, just not on the command line.
_S3_LIST_OPERAND = "xargs 或 --pathspec-from-file 传入的路径"


def _git_add_operands(cmd: str, base_cwd: str) -> list[str]:
    """Path operands of every `git add` the line runs, shell lines handed over included (_reads).

    Paths that arrive through xargs or `--pathspec-from-file` are represented
    by one `_S3_LIST_OPERAND`. A parser defect ends the reading where it stands,
    keeping what was read so far.
    """
    operands: list[str] = []
    try:
        for words, runs in _reads(_S3_BACKSLASH_SEPARATOR_RE.sub("/", cmd)):
            via_xargs = any("xargs" in run.via for run in runs)
            for call in _git_invocations(words, base_cwd, runs):
                if not call.args or call.args[0] not in _S3_ADD_VERBS:
                    continue
                flags, paths = _split_flags_operands(call.args[1:])
                operands.extend(paths)
                if via_xargs or any(f.startswith("--pathspec-from-file") for f in flags):
                    operands.append(_S3_LIST_OPERAND)
    except Exception:
        pass
    return operands


def _check_git_add_sensitive(cmd: str, base_cwd: str) -> list[str]:
    """S3: block `git add` of secret-bearing files. Returns advisories; blocks via exit(2).

    Operands that only exist at runtime (`$FILE`, `xargs git add`, `find -exec
    git add {}`) are never blocked on a guess; they get one advisory, since the
    file names this check exists for cannot be seen. A command S3 cannot see as
    a `git add` at all (`eval "$CMD"`) gets nothing: a reminder on every eval
    would be noise. A parser defect skips its segment rather than crash the
    hook, which would take the S4-S6 guards after it down too.
    """
    warnings: list[str] = []
    unseen: list[str] = []
    for operand in _git_add_operands(cmd, base_cwd):
        kind = _s3_sensitive_kind(operand)
        if kind:
            _block(
                f"[OS BLOCK] 拒绝 git add 敏感文件 {operand}（命中 {kind}）："
                "密钥与本地配置不进版本库。模板文件请用 .example/.sample/.template/.dist 后缀；"
                "确需提交请由用户本人手动执行，不要重放这条被拦的命令。",
                "blocked_secret_add", {"file": operand},
            )
        if _s3_is_unseen(operand):
            if operand not in unseen:
                unseen.append(operand)
            continue
        if "credentials" in operand.lower():
            # A name, not proof of a secret: warn, never block.
            warnings.append(
                f"[安全] 安全：git add 的目标 {operand} 像凭据文件，"
                "请确认它不含密钥且已在 .gitignore 中"
            )
    if unseen:
        warnings.append(
            f"[安全] 注意：git add 的目标要到运行时才确定（{'、'.join(unseen)}），"
            "敏感文件拦截看不到真实文件名，请确认其中没有 .env、私钥或 .pem/.key 文件"
        )
    return warnings


def _guards_due(payload: dict | bytes | None) -> tuple[str, ...]:
    """The guards that read this tool call, for the watchdog to answer for before they have run.

    "S4" for a Bash line that tears down, "S5" for one that commits, judged from
    the same walk the guards make, on the same text and directory.
    """
    call = _bash_call(_payload(payload) if isinstance(payload, bytes) else payload)
    if call is None:
        return ()
    cmd, base_cwd = call
    return tuple(guard for guard, reads in (("S4", _tears_down_on), ("S5", _commits_on)) if reads(cmd, base_cwd))


def _check_local_guards(event_data: dict) -> list[str]:
    """S3, S4, S5, S6 (blocking) and the S1 command warnings: no OS API needed.

    Runs before any HTTP this hook makes. Claude Code kills the hook at 5s and
    then runs the tool anyway, so a verdict queued behind a stalled API call is
    a verdict that never happens (measured: a model-less Agent dispatch went
    through unblocked while the API stalled). Returns advisories; blocks by
    exiting with code 2.
    """
    tool_name = event_data.get("tool_name", "")
    warnings: list[str] = []
    _WATCHDOG.said = warnings  # what the watchdog says if time runs out with no guard at work
    tool_input = event_data.get("tool_input", {})
    _EVENT_CTX["session_id"] = str(event_data.get("session_id") or "")
    _EVENT_CTX["cwd"] = str(event_data.get("cwd") or os.getcwd())

    # S1: dangerous command warnings (Bash). Recursive delete of the root or
    # home directory itself is left to Claude Code's own dangerous-removal
    # check, which parses the command and asks the user even in bypass mode;
    # the regex that used to hard-block it here fired on home subdirectories
    # and on quoted text instead (measured: 9 blocks, all false). One spelling
    # is covered by neither side: a bare `$HOME` operand with no trailing slash
    # (Claude Code's variable-path rule needs the slash, and the removed regex
    # never matched it either). Not closed here on purpose: a PreToolUse
    # warning is only read after the deletion has run, and a block would fire
    # on sandbox scripts that point HOME at a temp directory first.
    if tool_name == "Bash":
        cmd = tool_input.get("command", "")
        # S1 scans the text of the command line: heredoc bodies (a commit message,
        # a file being written) are not part of it. S3-S5 read the line through the
        # lexer, which hands each heredoc to its command (a shell runs it as a script).
        cmd_for_s1 = _strip_heredocs(cmd)
        cmd_lower = cmd_for_s1.lower()
        # Recursive delete of a wildcard -> warning
        if re.search(r"rm\s+-[^\s]*[rR][^\s]*\s+\*", cmd_for_s1):
            warnings.append("[安全] 危险：检测到递归删除通配符命令，请确认操作目标")
        # Destructive database operations
        if re.search(r"\b(DROP\s+TABLE|DROP\s+DATABASE|TRUNCATE)\b", cmd_for_s1, re.IGNORECASE):
            warnings.append("[安全] 危险：检测到数据库破坏性操作（DROP/TRUNCATE），请确认")
        # force push
        if "push" in cmd_lower and "--force" in cmd_lower:
            warnings.append("[安全] 注意：检测到force push，可能覆盖远程历史")
        # Overly permissive file permissions
        if "chmod 777" in cmd_for_s1:
            warnings.append("[安全] 安全：过度开放的文件权限（chmod 777），建议使用更严格的权限")

        base_cwd = event_data.get("cwd") or os.getcwd()
        # S3: sensitive files in `git add` -> exit(2) hard block
        warnings.extend(_check_git_add_sensitive(cmd, base_cwd))

        # S4: Worktree teardown protection - never tear down work git cannot get
        # back. Covers `git worktree remove`, ref deletion (`git branch -d/-D`,
        # `git update-ref -d`) and raw `rm -rf` against a worktree directory (the
        # last bypasses git's own dirty-tree check entirely). See
        # docs/worktree-teardown-guard-design.md for the design and rationale, and
        # the criterion block in teardown_guard.py for the 2026-08-14 change
        # (reachability instead of "landed on the default branch") plus the
        # round-2 hardening of the command recognition.
        #
        # Ref deletion is checked for EVERY branch, not only `worktree-*` ones:
        # once a worktree removal no longer hard-blocks committed work, deleting
        # the branch is the only remaining way to lose it, and real work branches
        # are named chore/…, feature/… just as often. Under a reachability
        # criterion the scope costs nothing - a branch whose commits any other ref
        # still reaches passes regardless of its name.
        warnings.extend(_check_worktree_teardown_guard(cmd, base_cwd))

        # S5: commit-time branch ownership assertion (A1', debate 503e07f1).
        # Same domain as S4 - both are read-only git assertions guarding the
        # multi-session worktree discipline - but at the opposite end: S4 stops
        # finished work from being torn down, S5 stops new work from landing on
        # someone else's branch. PreToolUse only: asserting after the commit has
        # already been made answers a question nobody can act on any more.
        if event_data.get("hook_event_name") == "PreToolUse":
            warnings.extend(_check_commit_branch_ownership(event_data, cmd, base_cwd))

    # S6: dispatch model tier gate - see the driver above.
    # PreToolUse only: a model argument checked after the agent already started
    # answers a question nobody can act on any more.
    if event_data.get("hook_event_name") == "PreToolUse":
        warnings.extend(_check_dispatch_model_tier(event_data))

    return warnings


# ── Task-wall match for a dispatched agent ───────────────────────────────────
#
# Splitting on whitespace and asking for two shared words never matched a
# Chinese prompt against a Chinese title, so the "not on the task wall" advisory
# fired on work that was on the wall (87 false reminders in two weeks). Latin
# words stay whole; a CJK run is cut at common function characters and read as
# overlapping character pairs, which is what a Chinese word boundary cannot
# otherwise be found from without a dictionary. A title matches when the prompt
# covers enough of it; a task id quoted in the prompt matches outright.
_MATCH_WORD_RE = re.compile(r"[a-z0-9_]{2,}")
_MATCH_CJK_RUN_RE = re.compile("[\u3400-\u9fff\uf900-\ufaff]+")
_MATCH_CJK_FUNCTION_CHARS = re.compile(r"[的了和与]")
_MATCH_STOP_WORDS = frozenset({"the", "to", "for", "and", "of", "in", "on", "an", "is"})
_TASK_ID_PREFIX_LEN = 8


def _match_tokens(text: str) -> set[str]:
    text = text.lower()
    tokens = {w for w in _MATCH_WORD_RE.findall(text) if w not in _MATCH_STOP_WORDS}
    for run in _MATCH_CJK_RUN_RE.findall(text):
        for part in _MATCH_CJK_FUNCTION_CHARS.split(run):
            if len(part) == 1:
                tokens.add(part)
            tokens.update(part[i : i + 2] for i in range(len(part) - 1))
    return tokens


def _dispatch_matches_task(task: dict, text: str, text_tokens: set[str]) -> bool:
    """True when the dispatched work reads as this wall item.

    Covering at least two of the title's tokens and 30% of them errs toward a
    match: a missed advisory costs nothing, a false one teaches the model to
    ignore the hook.
    """
    task_id = str(task.get("id") or "")
    if len(task_id) >= _TASK_ID_PREFIX_LEN and task_id[:_TASK_ID_PREFIX_LEN].lower() in text:
        return True
    title_tokens = _match_tokens(task.get("title") or "")
    if not title_tokens:
        return False
    shared = len(title_tokens & text_tokens)
    return shared >= min(2, len(title_tokens)) and shared * 10 >= len(title_tokens) * 3


def _wants_task_wall_check(event_data: dict) -> bool:
    """An Agent dispatched with a name or team: the one advisory that asks the OS API."""
    tool_input = event_data.get("tool_input")
    return (
        event_data.get("tool_name") == "Agent"
        and isinstance(tool_input, dict)
        and bool(tool_input.get("team_name") or tool_input.get("name"))
    )


def _check_agent_task_wall(
    input_dict: dict, state: dict, session_id: str, project_id: str | None, http: dict
) -> list[str]:
    """An Agent dispatched with a name: is the work it carries on the task wall?"""
    warnings: list[str] = []
    has_active_task = False
    active_teams: list[dict] = []
    api_url = _get_api_url()
    try:
        teams = _get_data_list(api_url, "/api/teams", project_id, http)
        active_teams = [t for t in teams if t.get("status") == "active"]
        if active_teams:
            team_id = active_teams[0].get("id", "")
            if team_id:
                tasks = _get_data_list(api_url, f"/api/teams/{team_id}/tasks", project_id, http)
                has_active_task = any(
                    t.get("status") in ("running", "in_progress") for t in tasks
                )
    except Exception:
        has_active_task = True  # API unavailable, don't nag

    # Fallback: project-level tasks (team_id=None) when no team task is running
    if not has_active_task:
        try:
            if active_teams and active_teams[0].get("project_id"):
                pid = active_teams[0]["project_id"]
                proj_data = _get_json_once(
                    api_url, f"/api/projects/{pid}/tasks/running-count", project_id, http
                )
                if proj_data.get("count", 0) > 0:
                    has_active_task = True
        except Exception:
            pass

    if not has_active_task:
        warnings.append(
            "[OS提醒] 当前无进行中任务。派 Agent 干活前先 task_create 把这件事上墙，"
            "否则产出无处记账。"
        )
        return warnings

    text = f"{input_dict.get('prompt', '')} {input_dict.get('description', '')}".lower()
    if not text.strip() or not project_id:
        return warnings
    try:
        wall = _get_json_once(
            api_url,
            f"/api/projects/{project_id}/task-wall?limit=20&include_completed=false",
            project_id,
            http,
        )
    except Exception:
        return warnings  # advisory only
    if not isinstance(wall, dict):
        return warnings
    wall_tasks: list[dict] = []
    for group in (wall.get("wall") or {}).values():
        if isinstance(group, list):
            wall_tasks.extend(t for t in group if isinstance(t, dict))
    open_tasks = [t for t in wall_tasks if t.get("status") in ("pending", "running")]
    if not open_tasks:
        return warnings
    text_tokens = _match_tokens(text)
    if any(_dispatch_matches_task(t, text, text_tokens) for t in open_tasks):
        return warnings
    # Once an hour per session: the throttle key used to be global, so one
    # session's reminder silenced every other session for the hour.
    bucket = _session_bucket(state, session_id)
    now = time.time()
    if now - bucket.get("wall_match_reminder_at", 0) >= 3600:
        bucket["wall_match_reminder_at"] = now
        # Loaded here, not at import: a block explains itself on stderr (exit 2), so
        # nothing may write there ahead of it on the calls that never quote a title.
        sanitize = _load_sanitizer()
        titles = "、".join(
            (sanitize(str(t.get("title") or "")) or "?")[:20] for t in open_tasks[:3]
        )
        warnings.append(
            f"[OS提醒] 此Agent工作未匹配到任务墙项（墙上有：{titles}）。"
            "确认此工作已在任务墙登记？→ task_create 上墙"
        )
    return warnings


def _check_workflow_reminders(
    event_data: dict,
    state: dict,
    project_id: str | None = None,
    http: dict | None = None,
    guard_warnings: list[str] | None = None,
) -> list[str]:
    """Advisory reminders for the call about to run, local guard output included.

    `guard_warnings`: output of _check_local_guards when the caller already ran
    it (main() does, before any HTTP); otherwise the guards run here, first.
    `http`: per-invocation GET memo, see _get_json_once.
    """
    if guard_warnings is None:
        guard_warnings = _check_local_guards(event_data)
    if http is None:
        http = {}
    tool_name = event_data.get("tool_name", "")
    session_id = event_data.get("session_id", "")
    tool_input = event_data.get("tool_input", {})
    if not isinstance(tool_input, dict):
        tool_input = {}
    warnings: list[str] = []

    # Workflow (CC orchestration) - soft reminder so the run's output flows back
    # into OS. Once per session: the two steps do not change between runs.
    if tool_name == "Workflow":
        bucket = _session_bucket(state, session_id)
        if not bucket.get("workflow_reminder_shown"):
            bucket["workflow_reminder_shown"] = True
            warnings.append(
                "[OS提醒] Workflow 运行已自动追踪成团队。仍需你做两件事："
                "① task_create 把总任务上墙；② 在每个 workflow agent 的 prompt 里嵌回写指令"
                "（ToolSearch 加载 task_memo_add/report_save 后调用），否则内部产出不入 OS。"
                "模板见 skill /os-workflow。"
            )

    # Agent dispatched with a name: the work should be on the task wall.
    if _wants_task_wall_check(event_data):
        warnings.extend(_check_agent_task_wall(tool_input, state, session_id, project_id, http))

    warnings.extend(guard_warnings)

    # S2: Sensitive information detection (Write/Edit)
    if tool_name in ("Write", "Edit"):
        # Get content to be written
        content = tool_input.get("content", "") or tool_input.get("new_string", "")
        # Hardcoded secret detection
        if re.search(
            r"(password|secret|api_key|token)\s*=\s*['\"][^'\"]+['\"]",
            content,
            re.IGNORECASE,
        ):
            warnings.append("[安全] 安全：检测到可能的硬编码密钥，建议使用环境变量")
        # .env file write reminder
        file_path = tool_input.get("file_path", "")
        if file_path.endswith(".env") or "/.env" in file_path or "\\.env" in file_path:
            warnings.append("[安全] 注意：.env文件不应提交到版本库，请确认.gitignore包含.env")
        # Reports data directory: only writes to the actual reports folders of
        # the OS data directory are pointed at report_save. Any other .md write
        # (README, docs, src) is left alone.
        if file_path.endswith(".md") and _is_report_data_file(file_path):
            warnings.append(
                "[OS提醒] 报告应通过 report_save 工具保存到数据库（直接写文件不会被系统追踪）。"
                "→ report_save(author=你的名字, topic=主题, content=markdown内容,"
                " report_type=research/design/analysis/meeting-minutes)"
            )

    return warnings


# ── First dispatch of a context ──────────────────────────────────────────────
#
# The session brief carries no Leader rules and no /loop suggestion any more
# (docs/session-brief-slim-design.md §4.2): the rules about dispatching come with
# the first Agent or Workflow call of a context, when they apply. Whether this
# context had them is the brief record's to say (user_notice.claim_dispatch_hint);
# nothing about it is kept in this file. A subagent's own dispatch (its payload
# names the agent) is not the session starting to dispatch.
_DISPATCH_TOOLS = frozenset({"Agent", "Workflow"})
_DISPATCH_HINT = (
    "[AI Team OS] 本会话开始派工：几次工具调用能做完的自己做，多文件实施与长调试派给成员；"
    "派出后不空等，继续推进其他方向（最多 3 个）。"
)


def _render_dispatch_hint() -> str:
    """The hint text; the /loop prompt's path (hook_core.loop_prompt) is quoted, so it is cleaned."""
    finder = getattr(_hook_core(), "loop_prompt", None)
    loop_prompt = finder() if finder is not None else None
    path = _load_sanitizer()(str(loop_prompt))[:300] if loop_prompt is not None else ""
    if not path:
        return _DISPATCH_HINT + "要持续盯产出可运行一次 /loop。"
    return _DISPATCH_HINT + f"要持续盯产出可运行一次 /loop（每轮做什么见 {path}）。"


def _claim_dispatch_hint(payload: dict):
    """(hint, marker) for the first dispatch of this context, the hint rendered before it is claimed.

    ("", None) for any other call, and with a notice module from before the
    hint (a half-updated install). Give the marker back when the output fails.
    """
    if payload.get("tool_name") not in _DISPATCH_TOOLS or payload.get("agent_id"):
        return "", None
    claim = getattr(_user_notice(), "claim_dispatch_hint", None)
    if claim is None:
        return "", None
    try:
        hint = _render_dispatch_hint()
        marker = claim("cc", str(payload.get("session_id") or ""))
    except Exception:
        return "", None
    return (hint, marker) if marker is not None else ("", None)


# Keys earlier versions kept at the top level of supervisor-state.json for
# reminders that no longer exist, or whose throttle moved into the per-session
# bucket. Dropped on the next save so the shared file stops carrying them.
_RETIRED_STATE_KEYS = (
    "leader_consecutive_calls",
    "last_taskwall_view",
    "bottleneck_check_count",
    "team_cleanup_check_count",
    "last_template_reminder",
    "last_memo_reminder",
    "pipeline_pending_warnings",
    "ultracode_hint_at",
    "last_dispatched_task_id",
    "last_dispatched_task_title",
    "workflow_reminder_at",
    "wall_match_reminder_at",
    "branch_ownership",  # S5 claims before task 3adfedf9; voided on upgrade, now in branch-claims.json
)


def main(started_at: float | None = None, raw: bytes | None = None) -> None:
    """Hook entry. `started_at`: monotonic time the hook process started.

    The script entry passes the module import time; an in-process caller that
    passes nothing gets a deadline counted from this call. Either way the
    deadline is disarmed on the way out (sys.exit included), so a later
    in-process caller never inherits an expired one. The watchdog runs for the
    script entry only (armed at import): its answer ends the process, which an
    in-process caller must never have done to it. `raw`: the tool call as the
    script entry has read it already; an in-process caller's comes from stdin.
    """
    global _READ_CACHE
    _arm_deadline(time.monotonic() if started_at is None else started_at, _hook_budget())
    _READ_CACHE = {}
    try:
        _main(sys.stdin.buffer.read() if raw is None else raw)
    finally:
        _WATCHDOG.stand_down()
        _disarm_deadline()
        _READ_CACHE = None


def _branch_switch_lines(payload: dict) -> tuple[list[str], list[str]]:
    """One user line per branch switch S5 found (once per session per switch), plus model notes."""
    lines: list[str] = []
    notes: list[str] = []
    switches = list(_BRANCH_SWITCHES)
    _BRANCH_SWITCHES.clear()
    if not switches:
        return lines, notes
    notice = _user_notice()
    if notice is None:
        return lines, notes
    for checkout, old, new in switches:
        got = notice.claim_local(
            "branch_switched",
            {"repo": os.path.basename(checkout.rstrip("/\\")) or checkout, "ob": old, "nb": new},
            host="cc", session_id=str(payload.get("session_id") or ""),
            cwd=str(payload.get("cwd") or os.getcwd()), event="PreToolUse",
            key=f"branch_switched:{notice.sha8(checkout)}:{old}:{new}", immediate=True,
        )
        if got:
            lines.append(got[0])
            notes.append(got[1])
    return lines, notes


def _main(raw: bytes) -> None:
    # Force UTF-8 output on Windows (default is gbk, causes garbled Chinese)
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    sys.stderr.reconfigure(encoding="utf-8")  # type: ignore[union-attr]

    payload = _payload(raw)
    if payload is None:
        return
    # Everything below is about the call that is about to run. PostToolUse
    # (still registered) stops here: no state read, no HTTP, no output.
    if payload.get("hook_event_name") != "PreToolUse":
        return

    _BRANCH_SWITCHES.clear()
    _WATCHDOG.due = _guards_due(payload)  # walked now, inside the deadline: the guards reuse the walk
    _note_step("开始评估之前（读共享状态）")
    state = _load_supervisor_state()
    base = copy.deepcopy(state)
    for key in _RETIRED_STATE_KEYS:
        state.pop(key, None)

    # 1. Local guards first (S1 warnings, S3-S6): no HTTP may run ahead of a blocking
    #    verdict. Their advisories are handed to _check_workflow_reminders below
    #    so they keep their place in the output.
    guard_warnings = _check_local_guards(payload)
    _WATCHDOG.stand_down()  # the guards have answered: the reminders below have their own timeouts

    # 2. Only the task-wall check on a named Agent dispatch needs the project
    #    (resolved once, cached per cwd); every other call makes no HTTP at all.
    #    `http` memoises the resolve and every advisory GET for this invocation.
    http: dict = {}
    project_id = None
    if _wants_task_wall_check(payload):
        project_id = _resolve_project_id(state, os.getcwd(), http=http)

    warnings = _check_workflow_reminders(
        payload, state, project_id=project_id, http=http, guard_warnings=guard_warnings
    )

    if state != base:
        _save_supervisor_state(state, base)

    user_lines, notes = _branch_switch_lines(payload)
    # Claimed last, right before the output, so a run killed in the API phase above keeps it owed.
    hint, marker = _claim_dispatch_hint(payload)
    if hint:
        warnings.insert(0, hint)

    if not _say(user_lines, warnings + notes) and marker is not None:
        _user_notice().release_dispatch_hint(marker)  # the hint never reached the host: the next dispatch gets it


def _say(user_lines: list[str], warnings: list[str]) -> bool:
    """Write this run's one output document when there is anything to say; whether it was written.

    Nothing to say -> print nothing. An empty hookSpecificOutput object on every
    call only added a blank attachment to the transcript.
    """
    if not warnings and not user_lines:
        return False

    notice = _user_notice()
    if notice is not None:
        # Never fills permissionDecision here either (see below): emit only
        # carries the user line and the model-only reminders. Only a block
        # (_block) denies.
        return bool(notice.emit("cc", "PreToolUse", user_text="\n".join(user_lines),
                                model_text="\n".join(warnings)))

    # 绝不填 permissionDecision（2026-07-27 用户裁定）：该字段是**可选**的表态位
    # （allow 直接放行 / deny 拒绝 / ask 询问 / 不给=不表态走 CC 默认流程），旧实现
    # 把它当成"PreToolUse 必须带的输出格式"每次填 allow，其优先级高于用户选的权限
    # 模式——default/plan/acceptEdits 一律被覆盖，Agent|Bash|Edit|Write|Workflow 五类
    # 工具的权限询问全被静音（30 天 43,605 次调用无一询问）。CC 自己有完整的权限模式
    # 供用户选择，OS 不替它做决定：本 hook 只注入提醒文本，权限交回 CC。
    output = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": "\n".join(warnings),
        }
    }
    sys.stdout.write(json.dumps(output))
    return True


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
    main(started_at=_HOOK_T0, raw=_WATCHDOG.raw)

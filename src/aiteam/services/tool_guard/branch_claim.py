"""Branch claims (S5): which session is committing on which branch of which checkout.

Why (2026-07-10 incident): two sessions shared one checkout, one
switched branches, and the other's commits silently landed on that branch -
"code disappeared" until reflog recovery. A session's first commit attempt in a
checkout claims the branch HEAD is on; while that session is still there, a
commit by any other session onto that branch is blocked.

"Still there" (maintainer rulings of 2026-11-28, task 3adfedf9):
  * A claim names the host process the session runs in (pid and start time),
    recorded only when the host's own session registry says that process runs that
    session. The claim holds while that process runs, with no expiry; once `ps` says
    the pid is gone or names a process started at another time, it has lapsed. A
    crash or a reboot needs no end event.
  * A Claude Code claim whose process could not be verified holds for ACTIVE_TTL after
    it was last recorded. It may hold too long; it never lets a live owner go early.
  * A Codex claim without a process holds only while its session's window is seen open,
    asked when another session is about to commit there (task 0e9d1ec7). Closed or not
    to be told, it has lapsed: most Codex sessions share one background process that
    outlives their windows, and a claim left by a closed one would block its own user's
    next session.
  * The owner is the session: its subagents commit in its name and never block
    one another. A claim is also its owner's when it names the very process the
    committing session runs in (a /clear starts a new session in the same process).

The store is branch-claims.json in the OS data directory, written by two parties
only: check() before a commit, in the service, and the release command. A write is a
compare-and-swap without a lock file (ruled out at run time): read the file and its
identity, decide, write a temp file, replace only if the file is still the one
read; otherwise read again and decide again. A decision to block writes nothing. The
service's own writers take turns at the check and the replace (_REPLACING), so no two
of them can both pass it.

Accepted residual risk (ruling C): the release command and the service can still
both pass the identity check in the instant between its stat and the other's replace;
the later file then wins whole. A release reported as done may be undone (the release
record goes with it; the blocked session meets the claim again), or a claim recorded
in that instant vanish (re-recorded on that session's next commit).

Entry points:
  check() - commit_guard, given the branch each commit lands on
  main()  - `python3 -m aiteam.services.tool_guard.branch_claim list | release ...`
"""

from __future__ import annotations

import calendar
import functools
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from aiteam.clock import utc_now
from aiteam.paths import os_data_dir
from aiteam.types import HarnessId

STORE_FILE = "branch-claims.json"
ACTIVE_TTL = 24 * 3600           # an unverifiable claim holds this long after it was last recorded
PRUNE_TTL = 7 * 24 * 3600        # a record this old goes on the next write, unless its process still runs
START_TOLERANCE_S = 2            # ps start times are whole seconds, and procps derives them from uptime
RELEASED_KEEP = 200              # release records kept in the store
_WRITE_ATTEMPTS = 8
_WRITE_MARGIN_S = 0.1            # what a write still needs, kept back from the deadline
_CLI_PS_TIMEOUT_S = 10.0         # the command line has no deadline; this only stops a hung ps
_WINDOW_S = 2.0                  # at most this long, and half of the time left, to find out about a window

# Claim states. ALIVE / UNKNOWN / OPEN hold the branch; GONE / EXPIRED / CLOSED do not.
# TIMEOUT and NO_ANSWER are what ps left open: out of time, or no usable answer.
# BY_WINDOW is what the record alone says of a claim that is OPEN or CLOSED with its window.
ALIVE, UNKNOWN, GONE, EXPIRED, TIMEOUT, NO_ANSWER = "alive", "unknown", "gone", "expired", "timeout", "no_answer"
BY_WINDOW, OPEN, CLOSED = "by_window", "open", "closed"
HOLDING = frozenset({ALIVE, UNKNOWN, NO_ANSWER, OPEN})  # an unanswered ps never lets a branch go


_REPLACING = threading.Lock()


@dataclass(frozen=True)
class Committer:
    """The session about to commit, as its host reports it."""

    session: str
    agent: str = ""  # the subagent, when it is one that commits
    # The host process this session runs in, {"pid", "start"}, by the host's own registry; None when
    # that cannot be told. Asked only when there is a branch to judge: it takes a `ps`.
    find_process: Callable[[Processes], dict | None] = lambda procs: None
    harness: HarnessId = HarnessId.CLAUDE_CODE
    # Whether the window of a Codex session, another one, is open, told within so many seconds; False when
    # that cannot be told. Asked only when that session's claim is in this commit's way.
    window_open: Callable[[str, float], bool] = lambda session, seconds: False


def _store_path() -> str:
    """FileNotFoundError when there is no data directory: it is never created here."""
    return str(os_data_dir() / STORE_FILE)


# ── Processes ────────────────────────────────────────────────────────────────


def parse_start(text: object) -> float | None:
    """Epoch seconds of a `LC_ALL=C TZ=UTC0 ps -o lstart=` stamp (the registry's procStart form)."""
    try:
        return float(calendar.timegm(time.strptime(" ".join(str(text).split()), "%a %b %d %H:%M:%S %Y")))
    except (ValueError, TypeError):
        return None


class Processes:
    """`ps` lookups for one run, cached per pid, bounded by the deadline alone when there is one."""

    def __init__(self, deadline: float | None = None):
        self.deadline = deadline
        self._starts: dict[int, float | str] = {}

    def start(self, pid: int) -> float | str:
        """Start time of process `pid` in epoch seconds, or GONE, TIMEOUT, NO_ANSWER."""
        if pid not in self._starts:
            self._starts[pid] = self._ask(pid)
        return self._starts[pid]

    def _ask(self, pid: int) -> float | str:
        if os.name != "posix" or pid <= 1:
            return NO_ANSWER
        timeout = _CLI_PS_TIMEOUT_S if self.deadline is None else self.deadline - time.monotonic()
        if timeout <= 0:
            return TIMEOUT
        env = {**os.environ, "LC_ALL": "C", "TZ": "UTC0"}  # read alike from every session
        try:
            done = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            return TIMEOUT
        except OSError:
            return NO_ANSWER
        if done.returncode == 1 and not done.stdout.strip() and not (done.stderr or "").strip():
            return GONE  # `ps -p` exits 1 and says nothing when there is no such process
        started = parse_start(done.stdout) if done.returncode == 0 else None
        return NO_ANSWER if started is None else started


def _is_host(host: object) -> bool:
    return (isinstance(host, dict) and isinstance(host.get("pid"), int)
            and isinstance(host.get("start"), (int, float)))


def _same_process(a: object, b: object) -> bool:
    return (_is_host(a) and _is_host(b) and a["pid"] == b["pid"]
            and abs(a["start"] - b["start"]) <= START_TOLERANCE_S)


def runs_since(procs: Processes, pid: int, recorded: float | None) -> dict | None:
    """{"pid", "start"} when process `pid` runs and started when the host's own record says; else None."""
    started = procs.start(pid)
    if not isinstance(started, float) or recorded is None or abs(started - recorded) > START_TOLERANCE_S:
        return None
    return {"pid": pid, "start": started}


def _ts(rec: dict) -> float:
    ts = rec.get("ts")
    return float(ts) if isinstance(ts, (int, float)) else 0.0


def _is_codex(rec: dict) -> bool:
    """A claim names its host only when that is not Claude Code: no claim did, when there was no other."""
    return rec.get("harness") == HarnessId.CODEX


def _program(rec: dict) -> str:
    return "Codex" if _is_codex(rec) else "Claude Code"


def status(rec: dict, now: float, procs: Processes) -> str:
    """Whether a claim holds, from its record and `ps` alone (no file is read or written)."""
    host = rec.get("host")
    if not _is_host(host):
        if _is_codex(rec):
            return BY_WINDOW
        return EXPIRED if now - _ts(rec) > ACTIVE_TTL else UNKNOWN
    started = procs.start(host["pid"])
    if isinstance(started, float):
        return ALIVE if abs(started - host["start"]) <= START_TOLERANCE_S else GONE
    return started


# ── Store ────────────────────────────────────────────────────────────────────


def _identity(st: os.stat_result) -> tuple[int, int, int]:
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def read_store() -> tuple[dict, tuple[int, int, int] | None]:
    """(store, identity of the file read); identity None when there is no file yet."""
    path = _store_path()
    data = None
    try:
        f = open(path, encoding="utf-8")
    except FileNotFoundError:
        identity = None
    else:
        with f:
            identity = _identity(os.fstat(f.fileno()))
            try:
                data = json.load(f)
            except (ValueError, UnicodeDecodeError):
                pass  # unreadable: the next write replaces it
    data = data if isinstance(data, dict) else {}
    claims = data.get("claims") if isinstance(data.get("claims"), dict) else {}
    released = data.get("released") if isinstance(data.get("released"), list) else []
    return {"version": 1, "released": released,
            "claims": {root: {sid: rec for sid, rec in held.items() if isinstance(rec, dict)}
                       for root, held in claims.items() if isinstance(held, dict)}}, identity


def _replace_if_unchanged(path: str, data: dict, expect: tuple[int, int, int] | None) -> bool:
    """Write `data` to `path` only if the file there is still `expect` (None: still absent)."""
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.{time.monotonic_ns()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        with _REPLACING:
            try:
                current = _identity(os.stat(path))
            except FileNotFoundError:
                current = None
            if current == expect:
                os.replace(tmp, path)
                return True
        os.unlink(tmp)
        return False
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _prune(store: dict, now: float, procs: Processes) -> None:
    """Drop records past PRUNE_TTL whose claim has lapsed; rides along with a write already due.

    One that goes by its window goes unasked: its owner's next commit there records it again.
    """
    for root in list(store["claims"]):
        held = store["claims"][root]
        for sid in [sid for sid, rec in held.items()
                    if now - _ts(rec) > PRUNE_TTL and status(rec, now, procs) in (GONE, EXPIRED, BY_WINDOW)]:
            del held[sid]
        if not held:
            del store["claims"][root]


# ── Before a commit ──────────────────────────────────────────────────────────


def _verdict() -> dict:
    return {"block": "", "branch": "", "warnings": [], "unfinished": [], "switches": []}


def check(committer: Committer, targets: list[tuple[str, str]], deadline: float | None = None) -> dict:
    """May this session commit on these (checkout root, branch) targets? Records its claims.

    Returns {"block": message or "", "branch", "warnings", "unfinished": reasons the
    check could not finish (the caller warns and does not block), "switches":
    (root, recorded branch, current branch) of branches switched under the session}.
    """
    procs = Processes(deadline)
    process = committer.find_process(procs)

    @functools.cache
    def by_window(session: str) -> str:
        seconds = _WINDOW_S if deadline is None else min(_WINDOW_S, (deadline - time.monotonic()) / 2)
        return OPEN if seconds > 0 and committer.window_open(session, seconds) else CLOSED

    def state_of(session: str, rec: dict) -> str:
        state = status(rec, time.time(), procs)
        return by_window(session) if state == BY_WINDOW else state

    verdict = _verdict()
    try:
        path = _store_path()
        for _attempt in range(_WRITE_ATTEMPTS):
            store, identity = read_store()
            before = json.dumps(store, sort_keys=True)
            verdict = _judge(store, committer, process, targets, state_of, time.time())
            if verdict["block"] or verdict["unfinished"] or json.dumps(store, sort_keys=True) == before:
                return verdict
            _prune(store, time.time(), procs)
            if deadline is not None and time.monotonic() > deadline - _WRITE_MARGIN_S:
                break
            if _replace_if_unchanged(path, store, identity):
                return verdict
    except FileNotFoundError:
        return _verdict()  # no data directory: no claim exists, and none can be kept
    except OSError:
        pass
    verdict["unfinished"].append("认领状态文件读写失败或没能及时写入（不可读写、持续被并发改写或时限已到），这次的认领没记下")
    return verdict


def _judge(store: dict, committer: Committer, process: dict | None, targets: list[tuple[str, str]],
           state_of: Callable[[str, dict], str], now: float) -> dict:
    """Decide on a fresh read, editing `store` in place; blocking returns before any edit is kept."""
    verdict, session = _verdict(), committer.session
    for root, branch in targets:
        held = store["claims"].get(root, {})
        mine = {sid for sid, rec in held.items() if sid == session or _same_process(rec.get("host"), process)}
        lapsed = []
        for sid, rec in held.items():
            if sid in mine or rec.get("branch") != branch:
                continue
            state = state_of(sid, rec)
            if state == TIMEOUT:
                verdict["unfinished"].append("查认领方的进程时用完了时限")
                return verdict
            if state in HOLDING:
                verdict.update(block=_held_text(root, branch, sid, rec, state, session, now), branch=branch)
                return verdict
            lapsed.append((sid, rec, state))
        if lapsed:
            verdict["warnings"].append(_takeover_note(root, branch, *max(lapsed, key=lambda i: _ts(i[1])), now))
            for sid, _rec, _state in lapsed:
                del held[sid]
        here = {sid for sid in mine if held[sid].get("branch") == branch}
        if session in here:
            own = held[session]
            if process is None and _is_codex(own) and _is_host(own.get("host")) and state_of(session, own) == GONE:
                own["host"] = None  # it goes on in a process it shares: by its window from now on
            _refresh_own(own, process, now)
        elif not here and mine:
            recorded = str(held[session if session in mine else min(mine)].get("branch") or "")
            verdict["warnings"].append(_switched_note(root, recorded, branch))
            verdict["switches"].append((root, recorded, branch))
        elif not here:
            claim = {"branch": branch, "ts": now, "host": process, "agent": committer.agent}
            if committer.harness != HarnessId.CLAUDE_CODE:
                claim["harness"] = committer.harness
            store["claims"].setdefault(root, held)[session] = claim
    return verdict


def _refresh_own(rec: dict, host: dict | None, now: float) -> None:
    """My claim on this branch. A recorded host is replaced only by a newly verified one, not
    cleared here (even once it has left: an unverifiable commit must not turn it into a fresh 24h
    claim); a claim without a host is refreshed."""
    if host is not None:
        if not _same_process(rec.get("host"), host):
            rec.update(host=host, ts=now)
    elif not _is_host(rec.get("host")):
        rec["ts"] = now


# ── Texts ────────────────────────────────────────────────────────────────────


def _local_time(ts: float) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(ts))


def _ago(seconds: float) -> str:
    return f"{max(seconds, 0) / 60:.0f} 分钟" if seconds < 3600 else f"{seconds / 3600:.1f} 小时"


def _owner(sid: str, rec: dict) -> str:
    return f"会话 {sid}" + (f"（子 agent {rec['agent']}）" if rec.get("agent") else "")


def release_command(checkout: str, branch: str, owner: str, by: str = "") -> str:
    """The exact `release` line for one claim, runnable as printed (POSIX quoting)."""
    import shlex

    argv = [sys.executable, "-P", "-m", "aiteam.services.tool_guard.branch_claim", "release",
            "--checkout", checkout, "--branch", branch, "--owner", owner]
    if by:
        argv += ["--by", by]
    return " ".join(shlex.quote(part) for part in argv)


def _held_text(root: str, branch: str, other: str, rec: dict, state: str, me: str, now: float) -> str:
    head = (f"[OS BLOCK] 分支所有权冲突：{root} 的分支「{branch}」由{_owner(other, rec)}认领"
            f"（记于 {_ago(now - _ts(rec))}前）。")
    tail = ("你正要把提交落到别人的分支上（2026-07-10 就是这样丢过代码）。"
            "请先 git worktree add 开自己的隔离工作区再提交。")
    if state == OPEN:
        return (head + f"认领方还在：它的 {_program(rec)} 窗口还开着，关掉那个窗口就能在这条分支上提交。" + tail
                + "需要接手这条分支时，请对方或用户关掉那个窗口。不要原样重放这条被拦的命令。")
    if state != UNKNOWN:
        return (head + f"认领方还在：它的 {_program(rec)} 进程 pid {rec['host']['pid']} 没有退出。" + tail
                + "需要接手这条分支时，请让对方结束会话，或请用户处理。不要原样重放这条被拦的命令。")
    return (head + "认领方是否还在无从核对（认领时没能核实它的 Claude Code 进程），认领有效到 "
            f"{_local_time(_ts(rec) + ACTIVE_TTL)}（本机时间）。" + tail
            + "只有确认对方已经不在（问用户），才运行下面这条命令释放它的认领（会留下记录），然后重新提交：\n"
            + release_command(root, branch, other, me) + "\n不要原样重放这条被拦的命令。")


def _takeover_note(root: str, branch: str, other: str, rec: dict, state: str, now: float) -> str:
    if state == GONE:
        why = f"但它的 {_program(rec)} 进程已经不在（会话已退出、崩溃或整机重启）"
        tail = "若它留下了没提交的改动，先看一眼再继续。"
    elif state == CLOSED:
        why = f"但没看到它的 {_program(rec)} 窗口还开着（已经关掉，或这次判断不了）"
        tail = "若它留下了没提交的改动，先看一眼再继续。"
    else:
        why = f"但该认领无从核对且已过期（{(now - _ts(rec)) / 3600:.1f} 小时前，超过 {ACTIVE_TTL // 3600}h）"
        tail = "若对方其实还活着，请先确认再提交。"
    return (f"[安全] 分支所有权提示：{root} 的分支「{branch}」原由{_owner(other, rec)}认领，"
            f"{why}——按合法接手处理，不拦。{tail}")


def _switched_note(root: str, recorded: str, branch: str) -> str:
    return (f"[安全] 分支所有权警告：你在 {root} 首次提交时记录的分支是「{recorded}」，当前 HEAD 却是「{branch}」。"
            "分支在你没留意时被换过（同一 checkout 被多方共用的典型征兆）。"
            "确认这就是你要提交的分支再继续；不是的话先 git checkout 回去。")


# ── Command line ─────────────────────────────────────────────────────────────


def _list(procs: Processes) -> int:
    store, _identity = read_store()
    now = time.time()
    rows = [(root, sid, rec) for root, held in store["claims"].items() for sid, rec in held.items()]
    for root, sid, rec in rows:
        print(f"{root}  「{rec.get('branch')}」  {_owner(sid, rec)}  {status(rec, now, procs)}  "
              f"记于 {_ago(now - _ts(rec))}前")
    if not rows:
        print("没有分支认领。")
    return 0


_VOID = "该认领已失效（宿主已离开或已过期），不会拦截，无需释放。"


def _cwd_or_unavailable() -> str:
    """The directory the release ran from, for the record; it may have been removed meanwhile."""
    try:
        return os.getcwd()
    except OSError:
        return "不可用"


def _same_path(a: str, b: str) -> bool:
    try:
        return os.path.realpath(a) == os.path.realpath(b)
    except OSError:  # a relative path with the current directory gone
        return False


def _release(args, procs: Processes) -> int:
    """End a claim that cannot be verified, inside its 24 hours; nothing else is released.

    A claim whose process still runs, or cannot be checked, is refused. A claim that
    does not exist, whose process has left, or that has expired blocks no one: it is
    reported as void and nothing is written (the next write that is due prunes it).
    """

    checkout = args.checkout  # made absolute by main()
    path = _store_path()
    for _attempt in range(_WRITE_ATTEMPTS):
        store, identity = read_store()
        root = next((r for r in store["claims"] if r == checkout), None) or next(
            (r for r in store["claims"] if _same_path(r, checkout)), checkout)
        held = store["claims"].get(root, {})
        rec = held.get(args.owner)
        state = status(rec, time.time(), procs) if rec is not None and rec.get("branch") == args.branch else None
        if state in (None, GONE, EXPIRED):
            print(_VOID)
            return 0
        if state == ALIVE:
            print(f"不能释放：会话 {args.owner} 的 {_program(rec)} 进程 pid {rec['host']['pid']} 没有退出。"
                  "请让对方结束会话，或请用户处理。", file=sys.stderr)
            return 1
        if state == BY_WINDOW:
            print(f"不用释放：会话 {args.owner} 的认领只在它的 {_program(rec)} 窗口开着时有效，"
                  "关掉那个窗口就能提交。", file=sys.stderr)
            return 1
        if state in (TIMEOUT, NO_ANSWER):
            print(f"不能释放：会话 {args.owner} 的进程是否还在，这次没查清（ps 没有答复）。请稍后重试。",
                  file=sys.stderr)
            return 1
        del held[args.owner]
        if not held:
            store["claims"].pop(root, None)
        store["released"] = [*store["released"], {
            "at": utc_now().astimezone().isoformat(timespec="seconds"), "checkout": root,
            "branch": args.branch, "owner": args.owner, "status": state, "claim": rec, "reason": args.reason,
            "by": args.by, "session": os.environ.get("CLAUDE_CODE_SESSION_ID", ""),
            "claude_pid": os.environ.get("CLAUDE_PID", ""), "uid": getattr(os, "getuid", lambda: -1)(),
            "cwd": _cwd_or_unavailable(),
        }][-RELEASED_KEEP:]
        if _replace_if_unchanged(path, store, identity):
            print(f"已释放：{root} 的「{args.branch}」原由会话 {args.owner} 认领（{state}），"
                  "已留下记录，现在可以提交了。")
            return 0
    print("认领状态文件持续被并发改写，没能写入，未释放任何认领；请重试。", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="branch_claim.py", description="查看与释放分支所有权认领（S5）。")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("list", help="列出所有认领及其状态")
    release = actions.add_parser("release", help="释放一个认领：只限无从核对、仍在 24 小时内的")
    release.add_argument("--checkout", required=True, help="仓库根目录（拦截提示里给出的那个）")
    release.add_argument("--branch", required=True)
    release.add_argument("--owner", required=True, help="认领方会话（拦截提示里给出的那个）")
    release.add_argument("--by", default="", help="谁在释放（自报；记录里另记当前会话）")
    release.add_argument("--reason", default="", help="释放理由，写进记录")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    if args.action == "release":
        try:
            args.checkout = os.path.abspath(args.checkout)
        except OSError:  # a relative --checkout, and the current directory is gone
            print("当前目录已不存在，相对路径的 --checkout 无从解析，未释放任何认领；"
                  "请改用绝对路径（拦截提示里给出的那个）。", file=sys.stderr)
            return 1
    try:
        _store_path()
    except FileNotFoundError:  # no data directory, and none is created here: no claim exists
        if args.action == "release":
            print(_VOID)
            return 0
        print("没有 OS 数据目录，也就没有任何分支认领。")
        return 1
    procs = Processes()
    try:
        return _list(procs) if args.action == "list" else _release(args, procs)
    except OSError as e:
        print(f"认领状态文件不可用（{e}），未释放任何认领。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

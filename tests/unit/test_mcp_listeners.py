"""Which processes hold a port's listener: the Linux lookup over a fabricated
procfs, the platform split, and a real descriptor reuse on Linux."""

import os
import signal
import socket
import struct
import subprocess
import sys
import time
from unittest.mock import Mock

import psutil
import pytest

from aiteam.runtime import listeners

PORT = 43123
_HEADER = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"


def test_old_listener_import_uses_same_probe_and_error():
    from aiteam.mcp import _listeners as compat

    assert compat.listener_pids is listeners.listener_pids
    assert compat.UnverifiedListenersError is listeners.UnverifiedListenersError


def test_linux_listener_probe_uses_the_callers_remaining_budget(procfs, monkeypatch):
    monkeypatch.setattr(listeners.sys, "platform", "linux")
    now = iter([10.0, 10.2])
    monkeypatch.setattr(listeners, "_monotonic", lambda: next(now))
    with pytest.raises(listeners.UnverifiedListenersError, match="time budget"):
        listeners.listener_pids(PORT, timeout=0.1)


def test_lsof_listener_probe_uses_the_callers_remaining_budget(monkeypatch):
    monkeypatch.setattr(listeners.sys, "platform", "darwin")
    monkeypatch.setattr(listeners, "psutil", None)
    monkeypatch.setattr(listeners, "_monotonic", lambda: 10.0)
    run = Mock(return_value=Mock(
        returncode=0, stdout=f"p111\nn127.0.0.1:{PORT}\np222\nn10.0.0.1:{PORT}\n", stderr="",
    ))
    monkeypatch.setattr(listeners.subprocess, "run", run)
    assert listeners.listener_pids(PORT, timeout=0.25) == {111}
    assert run.call_args.args[0][0] == "/usr/sbin/lsof"
    assert "-sTCP:LISTEN" in run.call_args.args[0]
    assert run.call_args.kwargs["timeout"] == 0.25


def _hex(ip: str) -> str:
    """An address as the kernel prints it in /proc/net/tcp*: 32-bit words in host order."""
    packed = socket.inet_pton(socket.AF_INET6 if ":" in ip else socket.AF_INET, ip)
    return "".join(f"{word:08X}" for word in struct.unpack(f"={len(packed) // 4}I", packed))


def _row(ip: str, port: int, state: str, inode: int) -> str:
    remote = _hex("::" if ":" in ip else "0.0.0.0")
    return (f"   0: {_hex(ip)}:{port:04X} {remote}:0000 {state} 00000000:00000000 00:00000000 "
            f"00000000  1000        0 {inode} 1 0000000000000000 100 0 0 10 0")


HIDDEN = None  # descriptors this user cannot read (another user's process, or one not dumpable)
GONE = "gone"  # a process that exited while the lookup ran: no descriptors, no status


@pytest.fixture
def procfs(tmp_path, monkeypatch):
    """Build a procfs under tmp_path: TCP tables (None leaves one out), per PID
    its descriptor links (or HIDDEN / GONE), its parent, state and effective uid."""
    monkeypatch.setattr(listeners, "_PROC", str(tmp_path))
    (tmp_path / "net").mkdir()
    hidden = []

    def build(tcp=(), tcp6=(), descriptors=None, parents=None, states=None, uids=None):
        for name, rows in (("tcp", tcp), ("tcp6", tcp6)):
            if rows is not None:
                (tmp_path / "net" / name).write_text(_HEADER + "".join(f"{row}\n" for row in rows))
        for pid, links in (descriptors or {}).items():
            process = tmp_path / str(pid)
            process.mkdir()
            if links == GONE:
                continue
            state = (states or {}).get(pid, "S (sleeping)")
            uid = (uids or {}).get(pid, os.getuid())
            (process / "status").write_text(f"Name:\tx\nState:\t{state}\nPPid:\t{(parents or {}).get(pid, 1)}\n"
                                            f"Uid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
            (process / "fd").mkdir()
            for number, target in (links or {}).items():
                os.symlink(target, process / "fd" / str(number))
            if links is HIDDEN:
                (process / "fd").chmod(0)
                hidden.append(process / "fd")

    yield build
    for directory in hidden:
        directory.chmod(0o700)


needs_permissions = pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0,
                                       reason="root reads every descriptor")


def test_listen_tables_give_local_listeners_on_the_port(procfs):
    procfs(
        tcp=[_row("127.0.0.1", PORT, "0A", 11), _row("0.0.0.0", PORT, "0A", 12),
             _row("10.0.0.1", PORT, "0A", 15), _row("127.0.0.1", PORT, "01", 17),
             _row("127.0.0.1", PORT + 1, "0A", 18)],
        tcp6=[_row("::1", PORT, "0A", 13), _row("::", PORT, "0A", 14),
              _row("::ffff:127.0.0.1", PORT, "0A", 16)],
    )
    assert listeners._listening_inodes(PORT, float("inf")) == {"11", "12", "13", "14"}


def test_every_holder_of_the_listening_socket_and_no_other(procfs):
    """A descriptor that now holds another socket, one shared with an unrelated
    child, makes nobody a listener; unreadable processes are passed over."""
    procfs(tcp=[_row("127.0.0.1", PORT, "0A", 11)], descriptors={
        100: {3: "socket:[11]", 9: "socket:[99]"},
        101: {3: "socket:[11]"},
        102: {4: "socket:[11]", 5: "/dev/null"},
        200: {7: "socket:[99]"},
        300: GONE,
    })
    assert listeners._proc_listener_pids(PORT) == {100, 101, 102}


def test_listener_without_a_visible_holder_is_unverified(procfs):
    """The IPv4 listener's holder is visible, the IPv6 one's is not (another
    user, hidepid, another PID namespace): no partial set passes for the owner."""
    procfs(tcp=[_row("127.0.0.1", PORT, "0A", 11)], tcp6=[_row("::1", PORT, "0A", 13)],
           descriptors={100: {3: "socket:[11]"}, 400: GONE})
    with pytest.raises(listeners.UnverifiedListenersError) as raised:
        listeners._proc_listener_pids(PORT)
    assert raised.value.pids == {100}
    assert "no holder" in raised.value.reason


@needs_permissions
@pytest.mark.parametrize("parents", [{101: 100}, {101: 102, 102: 100}], ids=["child", "grandchild"])
def test_hidden_process_below_a_holder_makes_listeners_unknown(procfs, parents):
    """A process below a visible holder may have inherited the socket; its
    descriptors cannot be read, so the visible holders are not the whole set."""
    procfs(tcp=[_row("127.0.0.1", PORT, "0A", 11)], parents=parents,
           descriptors={100: {3: "socket:[11]"}, 101: HIDDEN, 102: {}})
    with pytest.raises(listeners.UnverifiedListenersError, match="hide their descriptors") as raised:
        listeners._proc_listener_pids(PORT)
    assert raised.value.pids == {100}


@needs_permissions
def test_hidden_process_elsewhere_cannot_hold_the_socket(procfs):
    """Another user's daemon or our own undumpable agent (ssh-agent) is not
    below a holder: a socket reaches no process but by inheritance from one
    that holds it, so these are ignored, or a non-root lookup would never be
    complete."""
    procfs(tcp=[_row("127.0.0.1", PORT, "0A", 11)], parents={300: 1, 301: 2, 302: 300},
           descriptors={100: {3: "socket:[11]"}, 300: HIDDEN, 301: HIDDEN, 302: HIDDEN, 400: GONE})
    assert listeners._proc_listener_pids(PORT) == {100}


@needs_permissions
@pytest.mark.parametrize(("launcher", "uid_offset", "expected"), [
    (HIDDEN, 0, None),
    ({3: "socket:[11]"}, 0, {100, 200}),
    (HIDDEN, 1, {200}),
    ({}, 0, {200}),
], ids=["hidden_launcher", "visible_launcher", "other_user_parent", "parent_without_socket"])
def test_hidden_process_above_a_holder_makes_listeners_unknown(procfs, launcher, uid_offset, expected):
    """The Codex launcher binds the socket, hands it to uvicorn with --fd and
    keeps it until uvicorn exits: a hidden parent of a holder may hold it too.
    Another user's process cannot have made this user's socket, and past a
    readable ancestor without the socket (the shell) the chain no longer
    carries it, so the session's hidden sshd above it does not count."""
    # 40: an undumpable session process of this user (sshd), 50: the shell.
    procfs(tcp=[_row("127.0.0.1", PORT, "0A", 11)], parents={200: 100, 100: 50, 50: 40},
           uids={100: os.getuid() + uid_offset},
           descriptors={40: HIDDEN, 50: {}, 100: launcher, 200: {5: "socket:[11]"}})
    if expected is None:
        with pytest.raises(listeners.UnverifiedListenersError, match="hide their descriptors") as raised:
            listeners._proc_listener_pids(PORT)
        assert raised.value.pids == {200}
    else:
        assert listeners._proc_listener_pids(PORT) == expected


@needs_permissions
def test_zombie_below_a_holder_holds_nothing(procfs):
    """An exited child not yet reaped hides its descriptor directory, but a
    zombie has closed every descriptor."""
    procfs(tcp=[_row("127.0.0.1", PORT, "0A", 11)], parents={101: 100}, states={101: "Z (zombie)"},
           descriptors={100: {3: "socket:[11]"}, 101: HIDDEN})
    assert listeners._proc_listener_pids(PORT) == {100}


class _Clock:
    """A stand-in for the lookup's clock that moves only when a stage says so."""

    def __init__(self):
        self.now = 0.0

    def overrun(self, *args):
        self.now += listeners._LOOKUP_SECONDS + 1


@needs_permissions
@pytest.mark.parametrize("stage", ["_table_rows", "_process_links", "_process_status"])
def test_one_time_budget_covers_the_whole_lookup(procfs, monkeypatch, stage):
    """Reading each TCP table, each process's descriptors and each hidden
    process's parents share one deadline, checked before every such read: the
    read that overruns it is the last one."""
    procfs(tcp=[_row("127.0.0.1", PORT, "0A", 11)], tcp6=[], parents={101: 100},
           descriptors={100: {3: "socket:[11]"}, 101: HIDDEN, 102: {}})
    clock = _Clock()
    monkeypatch.setattr(listeners, "_monotonic", lambda: clock.now)
    slow = getattr(listeners, stage)
    reads = []
    monkeypatch.setattr(listeners, stage, lambda *args: (reads.append(args), clock.overrun(), slow(*args))[2])
    with pytest.raises(listeners.UnverifiedListenersError, match="time budget"):
        listeners._proc_listener_pids(PORT)
    assert len(reads) == 1, reads
    if stage == "_table_rows":
        assert reads[0][0].endswith("/net/tcp"), "the IPv6 table is not read past the deadline"


@needs_permissions
def test_no_status_is_read_past_the_deadline(procfs, monkeypatch):
    """The last descriptor read overruns the budget: no process status is read
    after it, the lookup is unverified."""
    procfs(tcp=[_row("127.0.0.1", PORT, "0A", 11)], parents={101: 100},
           descriptors={100: {3: "socket:[11]"}, 101: HIDDEN})
    clock = _Clock()
    monkeypatch.setattr(listeners, "_monotonic", lambda: clock.now)
    scanned = []
    read_links = listeners._process_links
    monkeypatch.setattr(listeners, "_process_links", lambda path: (
        scanned.append(path), clock.overrun() if len(scanned) == 2 else None, read_links(path))[2])
    status = Mock(side_effect=AssertionError("read a status past the deadline"))
    monkeypatch.setattr(listeners, "_process_status", status)
    with pytest.raises(listeners.UnverifiedListenersError, match="time budget"):
        listeners._proc_listener_pids(PORT)
    assert len(scanned) == 2
    status.assert_not_called()


def test_tables_read_past_the_deadline_never_answer_empty(procfs, monkeypatch):
    """The IPv6 table overruns the budget and neither table has a listener on
    the port: that is unverified, not a free port."""
    procfs(tcp=[_row("127.0.0.1", PORT + 1, "0A", 11)], tcp6=[_row("::1", PORT + 2, "0A", 12)])
    clock = _Clock()
    monkeypatch.setattr(listeners, "_monotonic", lambda: clock.now)
    tables = []
    read_rows = listeners._table_rows
    monkeypatch.setattr(listeners, "_table_rows", lambda path: (
        tables.append(path), clock.overrun() if len(tables) == 2 else None, read_rows(path))[2])
    with pytest.raises(listeners.UnverifiedListenersError, match="time budget"):
        listeners._proc_listener_pids(PORT)
    assert [path.rsplit("/", 1)[1] for path in tables] == ["tcp", "tcp6"]


@pytest.mark.parametrize("answer", [
    subprocess.TimeoutExpired(["lsof"], 3),
    FileNotFoundError("lsof"),
    Mock(returncode=1, stdout="", stderr="lsof: WARNING: compiled for a different kernel\n"),
    Mock(returncode=2, stdout="", stderr=""),
    Mock(returncode=0, stdout="pnot-a-pid\n", stderr=""),
    Mock(returncode=0, stdout="p111\nn10.0.0.1:43123\n", stderr="lsof: can't read process 222\n"),
], ids=["timeout", "missing", "warning", "error_exit", "unreadable", "read_errors_found_nothing"])
def test_lsof_that_cannot_answer_is_unverified(monkeypatch, answer):
    """Only lsof's own "no match" (exit 1, nothing but whitespace printed)
    means a free port. lsof also exits 0 after failing to read some processes
    (its darwin dproc.c carries on): with errors and no listener found, the
    port is not shown to be free."""
    run = Mock(side_effect=answer) if isinstance(answer, BaseException) else Mock(return_value=answer)
    monkeypatch.setattr(listeners.subprocess, "run", run)
    with pytest.raises(listeners.UnverifiedListenersError, match="lsof"):
        listeners._lsof_listener_pids(PORT)
    monkeypatch.setattr(listeners.subprocess, "run", Mock(return_value=Mock(returncode=1, stdout="", stderr=" \n")))
    assert listeners._lsof_listener_pids(PORT) == set()


def test_lsof_warning_with_some_listeners_reports_partial_result(monkeypatch):
    monkeypatch.setattr(listeners.subprocess, "run", Mock(return_value=Mock(
        returncode=0, stdout=f"p111\nn127.0.0.1:{PORT}\n", stderr="lsof: can't read process 222\n",
    )))
    with pytest.raises(listeners.UnverifiedListenersError, match="lsof") as raised:
        listeners._lsof_listener_pids(PORT)
    assert raised.value.pids == {111}


# As lsof 4.91 on macOS prints them for two disk images the system mounted as root.
_MOUNT_WARNINGS = "".join(
    f"lsof: WARNING: can't stat() hfs file system /private/var/folders/zz/x_n0000000000000/T/{image}.ioamount\n"
    f"      Output information may be incomplete.\n"
    f'      assuming "dev={device}" from mount table\n'
    for image, device in (("D6A3AE8D-1DE0", "100001c"), ("BB40F9E6-42FF", "100001e")))


def _lsof_answers(monkeypatch, returncode: int, stdout: str, stderr: str) -> None:
    monkeypatch.setattr(listeners.subprocess, "run", Mock(return_value=Mock(
        returncode=returncode, stdout=stdout, stderr=stderr)))


def test_mounts_lsof_cannot_stat_leave_the_listeners_verified(monkeypatch):
    _lsof_answers(monkeypatch, 0, f"p111\nn127.0.0.1:{PORT}\n", _MOUNT_WARNINGS)
    assert listeners._lsof_listener_pids(PORT) == {111}
    _lsof_answers(monkeypatch, 1, "", _MOUNT_WARNINGS)
    assert listeners._lsof_listener_pids(PORT) == set()


@pytest.mark.parametrize("stderr", [
    _MOUNT_WARNINGS + "lsof: can't read process 222\n",
    "lsof: can't read process 222\n" + _MOUNT_WARNINGS,
    _MOUNT_WARNINGS + "      process 222 skipped\n",
], ids=["after", "before", "indented"])
def test_another_complaint_among_the_mount_warnings_is_unverified(monkeypatch, stderr):
    _lsof_answers(monkeypatch, 0, f"p111\nn127.0.0.1:{PORT}\n", stderr)
    with pytest.raises(listeners.UnverifiedListenersError, match="process 222") as raised:
        listeners._lsof_listener_pids(PORT)
    assert raised.value.pids == {111}
    _lsof_answers(monkeypatch, 1, "", stderr)
    with pytest.raises(listeners.UnverifiedListenersError, match="process 222"):
        listeners._lsof_listener_pids(PORT)


@needs_permissions
def test_reread_past_the_deadline_names_the_holders_found(procfs, monkeypatch):
    """The TCP tables are read again after the scan; a deadline passed there
    still reports the listeners already identified."""
    procfs(tcp=[_row("127.0.0.1", PORT, "0A", 11)], tcp6=[], descriptors={100: {3: "socket:[11]"}})
    clock = _Clock()
    monkeypatch.setattr(listeners, "_monotonic", lambda: clock.now)
    tables = []
    read_rows = listeners._table_rows
    monkeypatch.setattr(listeners, "_table_rows", lambda path: (
        tables.append(path), clock.overrun() if len(tables) == 3 else None, read_rows(path))[2])
    with pytest.raises(listeners.UnverifiedListenersError, match="time budget") as raised:
        listeners._proc_listener_pids(PORT)
    assert len(tables) == 3
    assert raised.value.pids == {100}


def test_listeners_changing_during_the_scan_are_unverified(procfs, monkeypatch):
    procfs(descriptors={100: {3: "socket:[11]"}})
    monkeypatch.setattr(listeners, "_listening_inodes", Mock(side_effect=[{"11"}, {"11", "12"}]))
    with pytest.raises(listeners.UnverifiedListenersError, match="changed during the scan"):
        listeners._proc_listener_pids(PORT)


@pytest.mark.parametrize(("tcp", "tcp6", "unverified"), [
    (None, [], True),
    ([_row("127.0.0.1", PORT, "0A", 11)], None, False),
    (["   0: not-a-row"], [], True),
], ids=["no_ipv4_table", "no_ipv6_table", "malformed_row"])
def test_unreadable_listen_tables_are_unverified(procfs, tcp, tcp6, unverified):
    """Only the IPv6 table may be missing (IPv6 disabled)."""
    procfs(tcp=tcp, tcp6=tcp6, descriptors={100: {3: "socket:[11]"}})
    if unverified:
        with pytest.raises(listeners.UnverifiedListenersError):
            listeners._proc_listener_pids(PORT)
    else:
        assert listeners._proc_listener_pids(PORT) == {100}


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_only_linux_reads_proc(monkeypatch, platform):
    """psutil attributes a socket to all its holders only off Linux; Linux reads
    /proc even where psutil would answer."""
    monkeypatch.setattr(listeners.sys, "platform", platform)
    monkeypatch.setattr(listeners, "_proc_listener_pids", Mock(return_value={1}))
    monkeypatch.setattr(listeners, "_psutil_listener_pids", Mock(return_value={2}))
    assert listeners.listener_pids(PORT) == ({1} if platform == "linux" else {2})


def test_psutil_listener_without_a_holder_is_unverified(monkeypatch):
    seen = Mock(pid=111, status=psutil.CONN_LISTEN, laddr=Mock(ip="127.0.0.1", port=PORT))
    hidden = Mock(pid=None, status=psutil.CONN_LISTEN, laddr=Mock(ip="::1", port=PORT))
    monkeypatch.setattr(psutil, "net_connections", Mock(return_value=[seen, hidden]))
    with pytest.raises(listeners.UnverifiedListenersError) as raised:
        listeners._psutil_listener_pids(PORT)
    assert raised.value.pids == {111}


_UNDUMPABLE = (
    "import ctypes, os, pathlib, sys, time\n"
    "ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)  # PR_SET_DUMPABLE 0, like ssh-agent\n"
    "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()))\n"
    "time.sleep(60)\n"
)
# Forks the undumpable process away and exits: its parent is no longer this test.
_DETACHED = (
    "import os, sys\n"
    "if os.fork() == 0:\n"
    "    os.setsid()\n"
    "    os.execv(sys.executable, [sys.executable, '-c', sys.argv[1], sys.argv[2]])\n"
)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc")
@needs_permissions
@pytest.mark.parametrize("relation", ["below_the_holder", "detached"])
def test_undumpable_process_counts_only_below_a_holder(tmp_path, relation):
    """This process listens; an undumpable process it started keeps the
    listener too, so the lookup is unknown. One detached from it without the
    socket, like a session's ssh-agent, leaves the lookup complete, and so does
    the zombie of the process that detached it."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    port = server.getsockname()[1]
    ready = tmp_path / "pid"
    if relation == "below_the_holder":
        launcher = subprocess.Popen([sys.executable, "-c", _UNDUMPABLE, str(ready)], pass_fds=[server.fileno()])
    else:
        launcher = subprocess.Popen([sys.executable, "-c", _DETACHED, _UNDUMPABLE, str(ready)])
        # Exited but not reaped: a zombie below this process, holding nothing.
        os.waitid(os.P_PID, launcher.pid, os.WEXITED | os.WNOWAIT)
    try:
        for _ in range(100):
            if ready.exists() and ready.read_text():
                break
            time.sleep(0.05)
        hidden = int(ready.read_text())
        with pytest.raises(PermissionError):
            os.listdir(f"/proc/{hidden}/fd")
        if relation == "below_the_holder":
            with pytest.raises(listeners.UnverifiedListenersError, match="hide their descriptors"):
                listeners.listener_pids(port)
        else:
            assert listeners.listener_pids(port) == {os.getpid()}
    finally:
        if ready.exists() and ready.read_text():
            os.kill(int(ready.read_text()), signal.SIGKILL)
        launcher.kill()
        launcher.wait(timeout=5)
        server.close()


# The Codex launcher's shape: bind, hand the socket to a child with --fd-style
# fd passing, keep it until the child exits; here the launcher is undumpable.
_UNDUMPABLE_LAUNCHER = (
    "import ctypes, pathlib, socket, subprocess, sys\n"
    "listener = socket.socket()\n"
    "listener.bind(('127.0.0.1', 0))\n"
    "listener.listen()\n"
    "ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],\n"
    "                         pass_fds=[listener.fileno()])\n"
    "pathlib.Path(sys.argv[1]).write_text(f'{listener.getsockname()[1]} {child.pid}')\n"
    "child.wait()\n"
)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc")
@needs_permissions
def test_undumpable_launcher_above_the_server_makes_listeners_unknown(tmp_path):
    """The server child is visible, the launcher that keeps the socket is not:
    the lookup must not hand the child over as the only listener."""
    ready = tmp_path / "launched"
    launcher = subprocess.Popen([sys.executable, "-c", _UNDUMPABLE_LAUNCHER, str(ready)])
    child = None
    try:
        for _ in range(100):
            if ready.exists() and ready.read_text():
                break
            time.sleep(0.05)
        port, child = (int(field) for field in ready.read_text().split())
        with pytest.raises(listeners.UnverifiedListenersError, match="hide their descriptors") as raised:
            listeners.listener_pids(port)
        assert raised.value.pids == {child}
    finally:
        if child:
            os.kill(child, signal.SIGKILL)
        launcher.kill()
        launcher.wait(timeout=5)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc")
def test_reused_descriptor_never_makes_a_listener(monkeypatch):
    """psutil named this process's listener by a descriptor number that now
    holds another socket, one an unrelated child shares: the child is never
    taken for a listener on the port."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    port = server.getsockname()[1]
    shared, peer = socket.socketpair()
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], pass_fds=[shared.fileno()])
    try:
        stale = Mock(pid=os.getpid(), fd=shared.fileno(), status=psutil.CONN_LISTEN,
                     laddr=Mock(ip="127.0.0.1", port=port))
        monkeypatch.setattr(psutil, "net_connections", Mock(return_value=[stale]))
        assert listeners.listener_pids(port) == {os.getpid()}
    finally:
        child.kill()
        child.wait(timeout=5)
        for sock in (server, shared, peer):
            sock.close()

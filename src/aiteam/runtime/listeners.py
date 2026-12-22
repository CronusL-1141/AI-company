"""Which processes hold a loopback or wildcard TCP listener on a port.

On Linux the listening sockets come from this network namespace's TCP tables
(/proc/net/tcp and tcp6, by address, port and LISTEN state), and one pass over
/proc/*/fd finds every process holding one of them: a --reload or --workers API
shares one listening socket among its main and children, and psutil attributes
a socket to one of its holders only. Elsewhere psutil lists each process's
sockets, or lsof does where psutil refuses (macOS without root).

When the holders cannot all be seen, the lookup raises UnverifiedListenersError
instead of returning a partial set that would pass for a unique owner.
"""

from __future__ import annotations

import os
import re
import socket
import struct
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from typing import NamedTuple

try:
    import psutil
except ImportError:
    psutil = None

_PROC = "/proc"
_LOCAL_ADDRESSES = frozenset({"127.0.0.1", "0.0.0.0", "::1", "::"})
_TCP_LISTEN = "0A"
# One deadline for a whole Linux lookup, from the first TCP table read to the
# last /proc entry (81k descriptors took 0.14s on a test machine); past it the
# holders count as unverified rather than costing unbounded time.
_LOOKUP_SECONDS = 1.0
_monotonic = time.monotonic
# lsof looks at every mounted file system before it lists anything, and warns of each one
# it cannot stat (macOS mounts disk images only root can enter). No TCP socket is on one,
# so the listeners it goes on to list are complete.
_UNREADABLE_MOUNT = re.compile(
    r"^lsof: WARNING: can't stat\(\) .+ file system .+\n?(?:[ \t]+(?:Output information may be incomplete\."
    r"|assuming \"dev=\w+\" from mount table)\n?)*", re.MULTILINE)
# Parents traced above a hidden process before it counts as below a holder.
_MAX_ANCESTRY = 64


class UnverifiedListenersError(Exception):
    """Some holders of the port's listeners could not be seen; *pids* are those that were."""

    def __init__(self, port: int, reason: str, pids: set[int] | frozenset[int] = frozenset()):
        super().__init__(f"listeners on port {port} unverified: {reason}")
        self.port = port
        self.reason = reason
        self.pids = frozenset(pids)


def listener_pids(port: int, *, timeout: float | None = None) -> set[int]:
    """Every process holding a loopback/wildcard listener on *port*; raises
    UnverifiedListenersError when some holder cannot be seen."""
    if timeout is not None and timeout <= 0:
        raise UnverifiedListenersError(port, "the lookup has no remaining time budget")
    lookup = _proc_listener_pids if sys.platform.startswith("linux") else _psutil_listener_pids
    return lookup(port) if timeout is None else lookup(port, timeout)


def _proc_listener_pids(port: int, timeout: float | None = None) -> set[int]:
    budget = _LOOKUP_SECONDS if timeout is None else min(_LOOKUP_SECONDS, timeout)
    deadline = _monotonic() + budget
    pids = _proc_holders(port, deadline)
    # Whatever the lookup found, empty included, counts only inside the budget.
    _check_deadline(deadline, port, pids)
    return pids


def _proc_holders(port: int, deadline: float) -> set[int]:
    """The Linux lookup; every read in it is preceded by a deadline check."""
    inodes = _listening_inodes(port, deadline)
    if not inodes:
        return set()
    holders, hidden = _scan(inodes, port, deadline)
    pids = set().union(*holders.values())
    if len(holders) < len(inodes):
        # Another user's process, hidepid, or another PID namespace.
        raise UnverifiedListenersError(port, "a listening socket has no holder this user can inspect", pids)
    suspects = _hidden_relatives(pids, set(hidden), port, deadline)
    if suspects:
        raise UnverifiedListenersError(
            port, f"processes related to a holder hide their descriptors: {sorted(suspects)}", pids,
        )
    try:
        reread = _listening_inodes(port, deadline)
    except UnverifiedListenersError as exc:
        raise UnverifiedListenersError(port, exc.reason, pids) from exc
    if reread != inodes:
        raise UnverifiedListenersError(port, "the listening sockets changed during the scan", pids)
    return pids


def _check_deadline(deadline: float, port: int, pids: set[int] | frozenset[int] = frozenset()) -> None:
    if _monotonic() > deadline:
        raise UnverifiedListenersError(port, "the lookup ran past its time budget", pids)


def _listening_inodes(port: int, deadline: float) -> set[str]:
    """Socket inodes of this network namespace's local listeners on *port*."""
    inodes: set[str] = set()
    for table in ("tcp", "tcp6"):
        path = f"{_PROC}/net/{table}"
        _check_deadline(deadline, port)
        try:
            rows = _table_rows(path)
        except OSError as exc:
            raise UnverifiedListenersError(port, f"cannot read {path}: {exc}") from exc
        if rows is None:
            if table == "tcp6":  # absent with IPv6 disabled
                continue
            raise UnverifiedListenersError(port, f"{path} is missing")
        try:
            inodes.update(inode for row in rows if (inode := _row_inode(row, port)))
        except (IndexError, ValueError, OSError) as exc:
            raise UnverifiedListenersError(port, f"unreadable row in {path}: {exc}") from exc
    return inodes


def _table_rows(path: str) -> list[str] | None:
    """The rows of a /proc/net TCP table; None when it does not exist."""
    try:
        with open(path) as handle:
            return handle.read().splitlines()[1:]
    except FileNotFoundError:
        return None


def _row_inode(row: str, port: int) -> str | None:
    fields = row.split()
    address, _, port_hex = fields[1].partition(":")
    if (fields[3] == _TCP_LISTEN and int(port_hex, 16) == port and fields[9] != "0"
            and _address(address) in _LOCAL_ADDRESSES):
        return fields[9]
    return None


def _address(hex_address: str) -> str:
    """The kernel prints each 32-bit word of the address in host byte order."""
    words = [int(hex_address[start:start + 8], 16) for start in range(0, len(hex_address), 8)]
    family = socket.AF_INET if len(words) == 1 else socket.AF_INET6
    return socket.inet_ntop(family, struct.pack(f"={len(words)}I", *words))


def _scan(inodes: set[str], port: int, deadline: float) -> tuple[dict[str, set[int]], list[int]]:
    """One pass over /proc: the processes holding each of *inodes*, and the
    processes whose descriptors cannot be read."""
    targets = {f"socket:[{inode}]": inode for inode in inodes}
    holders: dict[str, set[int]] = {}
    hidden: list[int] = []
    for pid, process_dir in _processes(port):
        _check_deadline(deadline, port, set().union(*holders.values()))
        links = _process_links(process_dir)
        if links is None:
            hidden.append(pid)
            continue
        for link in links:
            if link in targets:
                holders.setdefault(targets[link], set()).add(pid)
    return holders, hidden


def _processes(port: int) -> Iterator[tuple[int, str]]:
    """(pid, /proc directory) of every process."""
    try:
        entries = os.scandir(_PROC)
    except OSError as exc:
        raise UnverifiedListenersError(port, f"cannot list {_PROC}: {exc}") from exc
    with entries:
        for entry in entries:
            if entry.name.isdigit():
                yield int(entry.name), entry.path


def _process_links(process_dir: str) -> list[str] | None:
    """Link targets of a process's descriptors: none once it has exited, None
    when they cannot be read (another user's process, or one not dumpable)."""
    try:
        with os.scandir(f"{process_dir}/fd") as descriptors:
            return [target for descriptor in descriptors if (target := _link_target(descriptor.path))]
    except (FileNotFoundError, ProcessLookupError):
        return []
    except OSError:
        return None


class _Status(NamedTuple):
    state: str | None
    parent: int | None
    uid: int | None  # effective


def _hidden_relatives(holders: set[int], hidden: set[int], port: int, deadline: float) -> set[int]:
    """Hidden processes that may hold the socket the visible *holders* hold.

    A socket reaches another process by inheritance (fork, or spawn passing
    the descriptor, as the Codex launcher hands it to uvicorn with --fd and
    keeps its own copy), else only by SCM_RIGHTS, which no API launch path
    uses. So these may hold it unseen: a live process below a holder, whatever
    its user; and one of this user's processes above a holder with only holders
    between them, which may have made the socket. Past a readable ancestor
    without the socket the chain no longer carries it; another user's process
    cannot have made this user's socket; a zombie holds nothing. Ignoring the
    rest (system daemons, an undumpable ssh-agent) keeps a non-root lookup
    from never completing.
    """
    statuses: dict[int, _Status] = {}

    def status(pid: int) -> _Status:
        if pid not in statuses:
            _check_deadline(deadline, port, holders)
            statuses[pid] = _process_status(pid)
        return statuses[pid]

    suspects = {pid for pid in hidden
                if status(pid).state not in (None, "Z", "X") and _below(pid, holders, status)}
    for holder in holders:
        parent = status(holder).parent
        for _ in range(_MAX_ANCESTRY):
            if parent is None or parent <= 1 or (parent not in holders and parent not in hidden):
                break
            if parent in hidden:
                if status(parent).uid == os.geteuid():
                    suspects.add(parent)
                break
            parent = status(parent).parent
    return suspects


def _below(pid: int, holders: set[int], status: Callable[[int], _Status]) -> bool:
    """Whether a holder is among *pid*'s ancestors; a chain too deep to finish counts as one."""
    parent = status(pid).parent
    for _ in range(_MAX_ANCESTRY):
        if parent in holders:
            return True
        if parent is None or parent <= 1:
            return False
        parent = status(parent).parent
    return True


def _process_status(pid: int) -> _Status:
    """State, parent and effective uid from /proc/<pid>/status, which every
    process may read; all None once it has exited."""
    state = parent = uid = None
    try:
        with open(f"{_PROC}/{pid}/status") as handle:
            for line in handle:
                key, _, value = line.partition(":")
                if key == "State":
                    state = value.split()[0]
                elif key == "PPid":
                    parent = int(value)
                elif key == "Uid":
                    uid = int(value.split()[1])
    except (OSError, ValueError, IndexError):
        return _Status(None, None, None)
    return _Status(state, parent, uid)


def _link_target(path: str) -> str | None:
    try:
        return os.readlink(path)
    except OSError:
        return None


def _psutil_listener_pids(port: int, timeout: float | None = None) -> set[int]:
    deadline = _monotonic() + timeout if timeout is not None else None
    if psutil is not None:
        try:
            pids = _system_listener_pids(port)
        except (psutil.Error, OSError):
            pass  # macOS without root needs lsof
        else:
            if deadline is not None:
                _check_deadline(deadline, port, pids)
            return pids
    if sys.platform == "win32":
        raise UnverifiedListenersError(port, "the Windows TCP table is unavailable")
    if deadline is None:
        return _lsof_listener_pids(port)
    remaining = deadline - _monotonic()
    if remaining <= 0:
        raise UnverifiedListenersError(port, "the lookup has no remaining time budget")
    pids = _lsof_listener_pids(port, min(3.0, remaining))
    _check_deadline(deadline, port, pids)
    return pids


def _system_listener_pids(port: int) -> set[int]:
    from aiteam.paths import is_loopback_host

    listening = [
        connection for connection in psutil.net_connections(kind="tcp")
        if connection.status == psutil.CONN_LISTEN and connection.laddr
        and connection.laddr.port == port
        and (connection.laddr.ip in _LOCAL_ADDRESSES or
             (sys.platform == "win32" and is_loopback_host(connection.laddr.ip)))
    ]
    pids = {connection.pid for connection in listening if connection.pid}
    if any(not connection.pid for connection in listening):
        raise UnverifiedListenersError(port, "a listening socket has no holder this user can inspect", pids)
    return pids


def _lsof_listener_pids(port: int, timeout: float = 3.0) -> set[int]:
    """Every process lsof lists with a loopback/wildcard listener on *port*.

    Taken where psutil refuses the system-wide socket list (macOS without
    root); lsof lists each process holding the socket. Only lsof's own "no
    match" (exit 1, nothing but whitespace printed) means none; a failure, a
    timeout, a warning or output that cannot be read leaves the listeners
    unverified: lsof can exit successfully after failing to read some processes.
    Its warnings of file systems it cannot stat say nothing of sockets and do not count.
    """
    # macOS GUI/CLI launch environments often omit /usr/sbin from PATH.
    lsof = "/usr/sbin/lsof" if sys.platform == "darwin" else "lsof"
    try:
        result = subprocess.run(
            [lsof, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpn"],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise UnverifiedListenersError(port, f"lsof failed: {exc}") from exc
    complaint = _UNREADABLE_MOUNT.sub("", result.stderr).strip()
    if result.returncode == 1 and not result.stdout and not complaint:
        return set()
    if result.returncode != 0:
        raise UnverifiedListenersError(port, f"lsof exited {result.returncode}: {complaint[:200]}")
    pids: set[int] = set()
    pid = None
    try:
        for line in result.stdout.splitlines():
            if line.startswith("p"):
                pid = int(line[1:])
            elif line.startswith("n") and pid and line[1:] in (
                f"127.0.0.1:{port}", f"[::1]:{port}", f"*:{port}",
            ):
                pids.add(pid)
    except ValueError as exc:
        raise UnverifiedListenersError(port, f"unreadable lsof output: {exc}") from exc
    if complaint:
        raise UnverifiedListenersError(port, f"lsof reported: {complaint[:200]}", pids)
    return pids

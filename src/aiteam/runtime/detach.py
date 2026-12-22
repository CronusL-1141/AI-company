"""Start a command in a new session, outside the launcher's process tree (POSIX).

aiteam.runtime.process runs this file as ``python -I -S detach.py FDS COMMAND...``, with
the descriptors COMMAND inherits already open and listed in FDS (comma separated). A
terminal host that closes a pane signals every process it finds under the pane by parent
PID, so the process the launcher started exits at once and its fork, which init adopts,
starts COMMAND with stdin and stdout on the null device.

The fork writes COMMAND's PID to its stdout and stays until its stdin closes, which is the
launcher letting COMMAND go. Until then COMMAND cannot be reaped even if it has exited, so
the PID names it. If it has exited by then, its exit code is the second line. After that
init adopts COMMAND too.

Standard library only: the interpreter runs isolated and without site, and nothing from
aiteam is imported.
"""

import os
import signal
import sys


def main() -> None:
    inherited, command = sys.argv[1], sys.argv[2:]
    if os.fork():
        os._exit(0)
    # An inherited SIG_IGN would reap COMMAND here before the launcher let it go.
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    null = os.open(os.devnull, os.O_RDWR)
    pid = os.posix_spawn(
        command[0], command, os.environ, setsid=True,
        # subprocess restores these for a new program (restore_signals); Python ignores them.
        setsigdef=(signal.SIGPIPE, signal.SIGXFSZ),
        file_actions=[(os.POSIX_SPAWN_DUP2, null, 0), (os.POSIX_SPAWN_DUP2, null, 1)],
    )
    # COMMAND's listener is not to stay bound here if COMMAND exits.
    for descriptor in filter(None, inherited.split(",")):
        os.close(int(descriptor))
    os.write(1, b"%d\n" % pid)
    os.read(0, 1)
    exited, status = os.waitpid(pid, os.WNOHANG)
    if exited:
        os.write(1, b"%d\n" % os.waitstatus_to_exitcode(status))


if __name__ == "__main__":
    main()

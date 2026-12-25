"""Start a command in a new session, outside the launcher's process tree (POSIX).

aiteam.runtime.process runs this file as ``python -I -B -S detach.py FDS COMMAND...``, with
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
import subprocess
import sys


def main() -> None:
    inherited = [int(descriptor) for descriptor in filter(None, sys.argv[1].split(","))]
    if os.fork():
        os._exit(0)
    # An inherited SIG_IGN would reap COMMAND here before the launcher let it go.
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    # Not os.posix_spawn: its setsid is missing from the Python the Linux desktop package carries.
    command = subprocess.Popen(sys.argv[2:], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               pass_fds=inherited, start_new_session=True)
    # COMMAND's listener is not to stay bound here if COMMAND exits.
    for descriptor in inherited:
        os.close(descriptor)
    os.write(1, b"%d\n" % command.pid)
    os.read(0, 1)
    if command.poll() is not None:
        os.write(1, b"%d\n" % command.returncode)


if __name__ == "__main__":
    main()

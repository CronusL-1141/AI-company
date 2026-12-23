"""Reading what lsof complains of.

lsof looks at every mounted file system before it lists anything, and warns of each one it
cannot stat (macOS mounts disk images only root can enter). Whether that leaves an answer
incomplete depends on what was asked, so callers get those mount points apart from
everything else it said.
"""

from __future__ import annotations

import re

_UNREADABLE_MOUNT = re.compile(
    r"^lsof: WARNING: can't stat\(\) .+? file system (.+)\n?(?:[ \t]+(?:Output information may be incomplete\."
    r"|assuming \"dev=\w+\" from mount table)\n?)*", re.MULTILINE)


def split_mount_warnings(stderr: str) -> tuple[list[str], str]:
    """The mount points lsof could not stat, spelled as it printed them, and its other complaints."""
    return _UNREADABLE_MOUNT.findall(stderr), _UNREADABLE_MOUNT.sub("", stderr).strip()

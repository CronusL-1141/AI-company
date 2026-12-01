#!/usr/bin/env python3
"""AI Team OS hook entry: runs the entry of this file's name from the version CURRENT names.

docs/atomic-install-design.md §3.3. Every registered entry at the root of a managed
hook folder holds these same bytes. Run as a script, it reads CURRENT once, binds
itself to versions/<CURRENT>/<its own name> by real path, and runs that file in its
own namespace as __main__, with __file__, sys.argv[0] and sys.path[0] pointing into
that version folder. Whatever the entry then loads beside itself comes from that one
folder, however the installers switch versions meanwhile.

A version without this entry has nothing to run: exit 0 (a new entry's stub lands
before the switch; a retired one stays registered until the registration is
reloaded). CURRENT unreadable or invalid, or its folder missing: one line on stderr
and exit 1, never 2, which Claude Code takes as a block. Loaded as a module (an
older entry still running from the flat layout loading a sibling by path), it
refuses with ImportError rather than mix versions.

Frozen bytes (scripts/hook_entry_freeze.json); every digest it ever had is listed in
hook_versions.STUB_SHA256. CURRENT's format never changes: one line of letters,
digits, ".", "_" and "-", at most 200 bytes.
"""

import os
import sys


def _aiteam_entry():
    """The compiled entry this stub runs, after binding __file__, argv[0] and path[0] to its version folder."""
    here = os.path.dirname(os.path.realpath(__file__))
    try:
        with open(os.path.join(here, "CURRENT"), "rb") as stream:
            raw = stream.read(201)
        line = raw.decode("ascii")
    except (OSError, UnicodeError):
        raw, line = b"", ""
    version = line[:-1] if line.endswith("\n") else line
    usable = (len(raw) <= 200 and version not in ("", ".", "..")
              and all(char.isalnum() or char in "._-" for char in version))
    folder = os.path.join(here, "versions", version)
    if not usable or not os.path.isdir(folder):
        problem = "CURRENT is unreadable or invalid" if not usable else f"versions/{version} is missing"
        sys.stderr.write(f"[aiteam-hook] {here}: {problem}; repair it with python3 install.py --update "
                         "(Codex: python3 scripts/codex_adapter.py update)\n")
        raise SystemExit(1)
    target = os.path.join(folder, os.path.basename(__file__))
    if not os.path.isfile(target):
        raise SystemExit(0)
    target = os.path.realpath(target)
    with open(target, "rb") as stream:
        code = compile(stream.read(), target, "exec", dont_inherit=True)
    globals()["__file__"] = target
    sys.argv[0] = target
    if sys.path and os.path.realpath(sys.path[0] or os.curdir) == here:
        sys.path[0] = os.path.dirname(target)
    return code


if __name__ != "__main__":
    raise ImportError("an AI Team OS hook entry stub runs as a script, never as a module")
_aiteam_code = _aiteam_entry()
del _aiteam_entry
exec(_aiteam_code, globals())

"""Replace a file's whole content in one rename.

A reader, or a crash, sees the old file or the new one, never a half-written one.
The caller decides whether the directory is created and how concurrent writers of
one file are serialized. The hook copies keep their own standard-library version.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path


def write_text_atomically(path: Path, text: str, *, fsync: bool = False) -> None:
    """Replace ``path`` with ``text`` (UTF-8) through a temporary file beside it.

    ``fsync`` flushes the temporary file to disk before the rename, so a power loss
    cannot leave the new name pointing at empty content. A failure removes the
    temporary file and leaves ``path`` as it was. The directory must exist.
    """
    handle = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False,
    )
    temporary = Path(handle.name)
    try:
        with handle:
            handle.write(text)
            if fsync:
                handle.flush()
                os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)  # gone already after a successful replace

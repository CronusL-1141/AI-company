"""An untitled session is named by the folder it last wrote a file in (aiteam.services.overview.folder_of)."""

from __future__ import annotations

import pytest

from aiteam.services.overview import folder_of


@pytest.mark.parametrize("path, root, folder", [
    ("/work/book/src/import/cmb.py", "/work/book", "src/import"),
    ("/work/book/README.md", "/work/book", "book"),
    ("/elsewhere/notes/2026/plan.md", "/work/book", "notes/2026"),
    ("/plan.md", "/work/book", None),
    ("{}", "/work/book", None),
    ("", "/work/book", None),
    ("/work/book/src/a.py", "", "book/src"),
], ids=["inside", "at-root", "outside", "top-level", "not-a-path", "empty", "no-root"])
def test_the_folder_a_person_would_name(path, root, folder):
    assert folder_of(path, root) == folder

"""Refuse a test id longer than LIMIT characters, at collection time (invariant I39).

A test with ``b"x" * 65537`` as a parameter once had a 65,627-character id, and the line
``-v`` printed for it broke the GitHub Actions log stream: every failure after it was
hidden. pytest 9.2 shortens one str or bytes value over 100 characters by itself, but not
an explicit id, an id joined from several values, or a short non-ASCII value that escaping
multiplies (one CJK character becomes six). Large parameters need an explicit short ``id``.

The check fails the module's collection, the way pytest reports any collection error,
so neither a plain run nor an xdist run prints the long id: the message carries its
length and the first characters only. ``tests/conftest.py`` registers this plugin.
"""

from __future__ import annotations

import pytest

LIMIT = 500
SHOWN = 120  # characters of an overlong id quoted in the message


@pytest.hookimpl(wrapper=True)
def pytest_pycollect_makeitem(collector, name, obj):
    result = yield
    produced = result if isinstance(result, list) else [result]
    overlong = [item.nodeid for item in produced if isinstance(item, pytest.Item) and len(item.nodeid) > LIMIT]
    if overlong:
        lines = "\n".join(f"  {len(nodeid)} chars: {nodeid[:SHOWN]}..." for nodeid in overlong)
        pytest.fail(f"test id longer than {LIMIT} characters; give the large parameter an explicit id "
                    f"(pytest.param(..., id=...) or ids=...):\n{lines}", pytrace=False)
    return result

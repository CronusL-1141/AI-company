"""Standard-library helpers newer than the oldest Python this package supports.

``requires-python`` in pyproject.toml names that Python. Import these from here, not from the
standard library, or the package stops importing there (v1.19.0 candidate: ``itertools.batched``,
3.12, stopped the CLI, the API and the MCP server on 3.11). Each takes the standard library's
own where it exists.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterable, Iterator
from typing import TypeVar

_T = TypeVar("_T")


def _batched(iterable: Iterable[_T], n: int) -> Iterator[tuple[_T, ...]]:
    """``itertools.batched`` (3.12): the items in tuples of ``n``, the last one possibly shorter."""
    if n < 1:
        raise ValueError("n must be at least one")
    iterator = iter(iterable)
    return iter(lambda: tuple(itertools.islice(iterator, n)), ())


batched = getattr(itertools, "batched", _batched)

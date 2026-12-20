"""aiteam.backports: the oldest supported Python gets what the standard library gives newer ones."""

from __future__ import annotations

import itertools

import pytest

from aiteam import backports


@pytest.mark.parametrize(("items", "n"), [
    pytest.param([], 3, id="empty"),
    pytest.param(range(7), 3, id="short-last"),
    pytest.param(range(6), 3, id="even"),
    pytest.param("ab", 5, id="one-short"),
    pytest.param({4, 2, 9}, 1, id="singles"),
])
def test_batched_on_any_python_gives_the_batches_of_the_standard_library(items, n) -> None:
    expected = [tuple(items)[start:start + n] for start in range(0, len(items), n)]
    assert list(backports._batched(iter(items), n)) == expected
    assert list(backports.batched(items, n)) == expected


def test_batched_refuses_a_batch_size_below_one_when_called() -> None:
    with pytest.raises(ValueError):
        backports._batched([1], 0)
    with pytest.raises(ValueError):
        backports.batched([1], 0)


@pytest.mark.skipif(not hasattr(itertools, "batched"), reason="the standard library's batched is 3.12")
def test_batched_is_the_standard_library_s_where_it_has_one() -> None:
    assert backports.batched is itertools.batched

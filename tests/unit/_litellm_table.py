"""LiteLLM table entries that list exactly the rates of catalog records, in the table's own spelling.

A test builds "a table that confirms the bundle" from the bundled records themselves, so it keeps
meaning that after the bundled tables are refreshed on release day. Rates are written as exact
JSON numbers (USD per token), as the real table writes them.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any

# Catalog tier -> the table's key suffix (services/pricing_litellm.TIER_SUFFIXES, inverted).
_OPENAI_SUFFIXES = {"standard": "", "fast": "_priority", "ultrafast": "_ultrafast", "batch": "_batches",
                    "flex": "_flex"}
_OPENAI_RATES = {"input": "input_cost_per_token", "cached_input": "cache_read_input_token_cost",
                 "cache_write": "cache_creation_input_token_cost", "output": "output_cost_per_token"}
_CLAUDE_RATES = {"input": "input_cost_per_token", "output": "output_cost_per_token",
                 "cache_write_5m": "cache_creation_input_token_cost",
                 "cache_write_1h": "cache_creation_input_token_cost_above_1hr",
                 "cache_read": "cache_read_input_token_cost"}
_NUMBER = re.compile(r'"#(-?[0-9.E+-]+)#"')


def per_token(per_million: Decimal) -> Decimal:
    return per_million.scaleb(-6)


def openai_entry(records: Iterable[Any], *, max_input_tokens: int, source: str | None = None) -> dict[str, Any]:
    """One model's entry listing the rates of ``records`` (one model, bands 0 and 272001 at most)."""
    entry: dict[str, Any] = {"litellm_provider": "openai", "mode": "chat", "max_input_tokens": max_input_tokens}
    if source is not None:
        entry["source"] = source
    for record in records:
        band = "_above_272k_tokens" if record.min_input_tokens else ""
        for name, key in _OPENAI_RATES.items():
            rate = getattr(record.rates, name)
            if rate is not None:
                entry[f"{key}{band}{_OPENAI_SUFFIXES[record.tier]}"] = per_token(rate)
    return entry


def claude_entry(records: Iterable[Any], *, max_input_tokens: int) -> dict[str, Any]:
    """One model's entry listing the rates of ``records`` (one model's current period): standard bands
    0 and 100001 at most, and a fast speed as the one multiplier the table gives for it."""
    rows = list(records)
    entry: dict[str, Any] = {"litellm_provider": "anthropic", "mode": "chat", "max_input_tokens": max_input_tokens}
    standard = [row for row in rows if row.speed == "standard"]
    for row in standard:
        band = "_above_100k_tokens" if row.min_input_tokens else ""
        for name, key in _CLAUDE_RATES.items():
            rate = getattr(row.rates, name)
            if rate is not None:
                entry[f"{key}{band}"] = per_token(rate)
    fast = [row for row in rows if row.speed == "fast"]
    if fast:
        (base,) = (row for row in standard if row.min_input_tokens == 0)
        factor = fast[0].rates.input / base.rates.input
        assert all(getattr(row.rates, name) == getattr(base.rates, name) * factor
                   for row in fast for name in _CLAUDE_RATES if getattr(row.rates, name) is not None)
        entry["provider_specific_entry"] = {"fast": factor}
    return entry


def table_text(table: Mapping[str, Any]) -> str:
    """``table`` as JSON with every Decimal written as an exact number."""
    def number(value: Any) -> str:
        if isinstance(value, Decimal):
            return f"#{value:E}#" if value else "#0#"
        raise TypeError(type(value).__name__)

    return _NUMBER.sub(r"\1", json.dumps(table, default=number))

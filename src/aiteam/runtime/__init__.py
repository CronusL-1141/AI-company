"""Shared, synchronous control of the local API. Call from a worker thread in async code."""

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aiteam.runtime.coordinator import apply, ensure, foreground_claim
    from aiteam.runtime.inspection import inspect
    from aiteam.runtime.registry import RuntimeConflict

__all__ = ["RuntimeConflict", "apply", "ensure", "foreground_claim", "inspect"]


def __getattr__(name: str):
    # Standalone uninstall and migration tools also use process identity.
    # Keep them usable before the API's Python dependencies are installed.
    if name not in __all__:
        raise AttributeError(name)
    module = {"inspect": "inspection", "RuntimeConflict": "registry"}.get(name, "coordinator")
    value = getattr(import_module(f".{module}", __name__), name)
    globals()[name] = value
    return value

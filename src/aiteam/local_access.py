"""Who may reach the local API: HTTP terms shared by the API, multi-host sync and the CLI.

* ``WRITE_METHODS``: the methods that change something. The API's boundary checks a
  browser's Origin on them; sync routing forwards them to the center.
* ``AITEAM_ALLOWED_HOSTS``: the Host names the API answers besides this machine's
  own (comma separated). ``aiteam up --allow-host`` writes it, the API reads it once
  at startup.

Standard library only, so any layer may import it.
"""

from __future__ import annotations

import os
from collections.abc import Iterable

WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

ALLOWED_HOSTS_ENV = "AITEAM_ALLOWED_HOSTS"


def normalise_host_name(name: str) -> str:
    """A Host name compared as a name: lower case, no IPv6 brackets, no trailing dot."""
    return name.strip().lower().removeprefix("[").removesuffix("]").rstrip(".")


def configured_hosts(raw: str | None = None) -> frozenset[str]:
    """The extra names in ``AITEAM_ALLOWED_HOSTS`` (or in ``raw``), normalised."""
    value = os.environ.get(ALLOWED_HOSTS_ENV, "") if raw is None else raw
    return frozenset(name for name in map(normalise_host_name, value.split(",")) if name)


def join_hosts(names: Iterable[str]) -> str:
    """The ``AITEAM_ALLOWED_HOSTS`` value naming ``names``."""
    return ",".join(sorted({normalise_host_name(name) for name in names if name.strip()}))

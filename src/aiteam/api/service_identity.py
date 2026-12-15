"""The identity reported by this API process."""

from __future__ import annotations

import os

from fastapi import Request

import aiteam

BUILD_ID = os.environ.get("AITEAM_BUILD_ID") or aiteam.__version__


def service_database(request: Request) -> str:
    """Return the database whose service lock this API holds, if any."""
    return str(getattr(request.app.state, "service_database", None) or "")

"""Explicit pytest collection of the manual API smoke script is safe."""

import runpy
import urllib.request
from pathlib import Path
from unittest.mock import Mock


def test_loading_manual_api_smoke_does_not_make_requests(monkeypatch):
    open_url = Mock(side_effect=AssertionError("manual smoke must not request the API on import"))
    monkeypatch.setattr(urllib.request, "urlopen", open_url)
    script = Path(__file__).resolve().parents[1] / "smoke_api_comprehensive.py"

    runpy.run_path(str(script))

    open_url.assert_not_called()

"""Unit tests for project registration check in session_bootstrap."""

from __future__ import annotations

import json
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

# ---------------------------------------------------------------------------
# Helpers to import bootstrap without triggering module-level side-effects
# ---------------------------------------------------------------------------

def _import_bootstrap():
    """Import session_bootstrap with API calls patched out."""
    with patch("urllib.request.urlopen"):
        import importlib

        import aiteam.hooks.session_bootstrap as mod
        importlib.reload(mod)
        return mod


# ---------------------------------------------------------------------------
# Tests for _resolve_place: where a session runs, as the API answers it
# ---------------------------------------------------------------------------

def _answer(body: dict) -> MagicMock:
    response = MagicMock()
    response.read.return_value = json.dumps(body).encode("utf-8")
    response.__enter__ = lambda s: s
    response.__exit__ = MagicMock(return_value=False)
    return response


class TestResolvePlace:
    """The production resolve response (ContextResolveResponse) is flat: project_id and project_name."""

    def _make_module(self):
        with patch("urllib.request.urlopen"):
            import importlib

            import aiteam.hooks.session_bootstrap as mod
            importlib.reload(mod)
            return mod

    def test_registered_project_via_context_resolve(self, tmp_path):
        mod = self._make_module()
        with patch("urllib.request.urlopen", return_value=_answer(
                {"project_id": "abc123", "project_name": "Test Project", "root_path": "/x", "created": False})):
            place = mod._resolve_place(str(tmp_path))
        assert (place.project_id, place.project_name, place.dismissed) == ("abc123", "Test Project", False)

    def test_an_answered_empty_project_id_is_unregistered(self, tmp_path):
        mod = self._make_module()
        with patch("urllib.request.urlopen", return_value=_answer(
                {"project_id": "", "project_name": "", "root_path": "", "created": False})):
            place = mod._resolve_place(str(tmp_path))
        assert place is not None and place.project_id == ""

    def test_dismissed_cwd_returns_is_dismissed_true(self, tmp_path, monkeypatch):
        """If cwd is in dismissed list, dismissed=True regardless of the API's answer."""
        # Isolate from the real data directory: the hook resolves it from HOME
        # (aiteam.paths), so point HOME at tmp_path, which has one.
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.delenv("AITEAM_DATA_DIR", raising=False)
        mod = self._make_module()
        cwd = str(tmp_path)
        cwd_norm = str(Path(cwd).resolve()).replace("\\", "/").lower()
        dismissed_file = tmp_path / ".aiteam" / "dismissed_projects.json"
        dismissed_file.parent.mkdir(parents=True, exist_ok=True)
        dismissed_file.write_text(json.dumps({"dismissed": [cwd_norm]}), encoding="utf-8")
        with patch("urllib.request.urlopen", return_value=_answer({"project_id": "", "project_name": ""})):
            place = mod._resolve_place(cwd)
        assert place.dismissed is True

    def test_an_unanswered_resolve_is_unknown_not_unregistered(self, tmp_path):
        """Refused (retried once), timed out, or a body without project_id: None, never "not registered"."""
        import urllib.error

        mod = self._make_module()
        refused = urllib.error.URLError(ConnectionRefusedError(61, "refused"))
        with patch("urllib.request.urlopen", side_effect=refused) as opened, patch("time.sleep"):
            assert mod._resolve_place(str(tmp_path)) is None
        assert opened.call_count == 2, "a restarting API refuses for a moment: one retry"
        with patch("urllib.request.urlopen", side_effect=TimeoutError()) as opened:
            assert mod._resolve_place(str(tmp_path)) is None
        assert opened.call_count == 1, "a timeout is not retried: the hook's budget is spent"
        with patch("urllib.request.urlopen", return_value=_answer({"detail": "busy"})):
            assert mod._resolve_place(str(tmp_path)) is None


# ---------------------------------------------------------------------------
# The registration prompt in the brief of a start
# ---------------------------------------------------------------------------

class TestBriefRegistrationSection:
    """A start's brief shows the registration prompt only in an unregistered, undismissed directory."""

    def _brief(self, *, is_registered, is_dismissed) -> str:
        with patch("urllib.request.urlopen"):
            import importlib

            import aiteam.hooks.session_bootstrap as mod
            importlib.reload(mod)
        place = mod._Place("/tmp/test-project", "p-registered" if is_registered else "",
                           "registered" if is_registered else "", is_dismissed)
        with ExitStack() as stack:
            stack.enter_context(patch.object(mod, "_resolve_place", return_value=place))
            stack.enter_context(patch.object(mod, "_api_get", return_value=None))
            stack.enter_context(patch.object(mod, "_fetch_direction_memories", return_value=[]))
            stack.enter_context(patch("os.getcwd", return_value="/tmp/test-project"))
            return mod.startup_context({"session_id": ""}, "startup").text

    def test_unregistered_not_dismissed_shows_prompt(self):
        briefing = self._brief(is_registered=False, is_dismissed=False)
        assert "未注册到 AI Team OS 项目系统" in briefing
        assert "dismiss_project_registration" in briefing
        assert "project_create" in briefing

    def test_unregistered_dismissed_no_prompt(self):
        briefing = self._brief(is_registered=False, is_dismissed=True)
        assert "未注册到 AI Team OS 项目系统" not in briefing

    def test_registered_project_no_registration_prompt(self):
        briefing = self._brief(is_registered=True, is_dismissed=False)
        assert "未注册到 AI Team OS 项目系统" not in briefing
        assert briefing.startswith("[AI Team OS] 项目「registered」。协议：")

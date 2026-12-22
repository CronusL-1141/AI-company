"""I48 (scripts/check_http_hooks.py): an http hook without a route in the service is caught."""

from __future__ import annotations

from testlib import script_module

from aiteam.hooks import http_hooks

checker = script_module("check_http_hooks")


def test_an_entry_no_route_answers_is_named():
    entries = http_hooks.entries("http://127.0.0.1:8000", lambda script, arg: f"{script} {arg}")
    assert checker.missing_routes(entries, {("POST", http_hooks.PATH)}) == []
    # The path is a GET, or belongs to another entry: Claude Code's POST would get a 405 or a 404.
    failures = checker.missing_routes(entries, {("GET", http_hooks.PATH), ("POST", "/api/hooks/event")})
    assert len(failures) == len(http_hooks.HTTP_HOOKS)
    assert all(http_hooks.PATH in failure for failure in failures)


def test_a_service_that_dropped_the_route_fails_the_check(monkeypatch, capsys):
    assert checker.main() == 0
    monkeypatch.setattr(http_hooks, "PATH", "/api/hooks/renamed")
    assert checker.main() == 1
    assert "/api/hooks/renamed" in capsys.readouterr().out

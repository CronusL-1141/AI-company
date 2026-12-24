"""Lifecycle contracts independent of the shared diagnostics writer."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import importlib.util
import os
import signal
import socket
import sys
import threading
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import psutil
import pytest
import uvicorn
from fastapi import FastAPI

SOURCE = Path(__file__).resolve().parents[2] / "src" / "aiteam"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def lifecycle(monkeypatch, tmp_path):
    events = []
    writer = ModuleType("aiteam.diagnostics")
    writer.record_event = lambda event, **fields: events.append({"event": event, **fields})
    writer.process_snapshot = Mock(return_value={"pid": 12345, "ppid": 12300, "pgid": 12200})
    writer.flush_diagnostics = Mock(return_value=True)
    monkeypatch.setenv("AITEAM_DIAGNOSTICS_DIR", str(tmp_path))
    # Keep lifespan database initialization isolated from a concurrently running
    # local API (and from other tests). The lifecycle contract does not need the
    # user's shared SQLite file; using it makes BEGIN IMMEDIATE race with uvicorn.
    monkeypatch.setenv("AITEAM_DB_PATH", str(tmp_path / "aiteam.db"))
    module = load_module("lifecycle_under_test", SOURCE / "api/lifecycle_diagnostics.py")
    monkeypatch.setattr(module, "diagnostics", writer)
    monkeypatch.setitem(sys.modules, "aiteam.api.lifecycle_diagnostics", module)
    return SimpleNamespace(module=module, writer=writer, events=events)


@pytest.fixture
def signal_handlers(monkeypatch, lifecycle):
    handlers = {signal.SIGTERM: Mock(), signal.SIGINT: Mock()}
    original = handlers.copy()

    def install(signum, handler):
        previous = handlers[signum]
        handlers[signum] = handler
        return previous

    monkeypatch.setattr(lifecycle.module.signal, "getsignal", handlers.__getitem__)
    monkeypatch.setattr(lifecycle.module.signal, "signal", install)
    return handlers, original


def test_signals_delegate_unchanged_and_restore(lifecycle, signal_handlers):
    handlers, original = signal_handlers
    frame = object()
    with lifecycle.module.observe_signals():
        handlers[signal.SIGTERM](signal.SIGTERM, frame)
        handlers[signal.SIGINT](signal.SIGINT, None)
        for signum, handler in original.items():
            handler.assert_called_once_with(signum, frame if signum == signal.SIGTERM else None)
    assert handlers == original
    assert lifecycle.events == [
        {"event": "api.signal.received", "signal": signum.name,
         "signal_number": int(signum), "sender_pid": "unknown",
         "startup_process": lifecycle.writer.process_snapshot.return_value,
         "signal_process": lifecycle.writer.process_snapshot.return_value}
        for signum in (signal.SIGTERM, signal.SIGINT)
    ]


@pytest.mark.parametrize("outcome", ["drained", "timeout", "error"])
def test_exit_drains_once_before_restoring_handlers(lifecycle, signal_handlers, outcome):
    handlers, original = signal_handlers
    handlers_at_flush = []

    def flush(*, timeout):
        handlers_at_flush.append(handlers.copy())
        if outcome == "error":
            raise OSError("private-canary")
        return outcome == "drained"

    lifecycle.writer.flush_diagnostics.side_effect = flush
    with lifecycle.module.observe_signals():
        lifecycle.module.record_lifecycle_event("api.startup.complete")
        handlers[signal.SIGTERM](signal.SIGTERM, None)
        lifecycle.writer.flush_diagnostics.assert_not_called()
    lifecycle.writer.flush_diagnostics.assert_called_once_with(timeout=0.25)
    assert all(handlers_at_flush[0][signum] is not handler for signum, handler in original.items())
    original[signal.SIGTERM].assert_called_once_with(signal.SIGTERM, None)
    assert handlers == original


def test_flush_failure_does_not_mask_original_exception(lifecycle, signal_handlers):
    handlers, original = signal_handlers
    error = RuntimeError("original error")
    lifecycle.writer.flush_diagnostics.side_effect = OSError("private-canary")
    with pytest.raises(RuntimeError) as caught, lifecycle.module.observe_signals():
        raise error
    assert caught.value is error
    assert handlers == original
    lifecycle.writer.flush_diagnostics.assert_called_once_with(timeout=0.25)


def test_interrupt_during_flush_still_restores_handlers(lifecycle, signal_handlers):
    handlers, original = signal_handlers
    lifecycle.writer.flush_diagnostics.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt), lifecycle.module.observe_signals():
        pass
    assert handlers == original
    lifecycle.writer.flush_diagnostics.assert_called_once_with(timeout=0.25)


def test_temporarily_missing_flush_method_keeps_handler_restoration(lifecycle, signal_handlers):
    handlers, original = signal_handlers
    del lifecycle.writer.flush_diagnostics
    with lifecycle.module.observe_signals():
        handlers[signal.SIGTERM](signal.SIGTERM, None)
    assert handlers == original


def test_repeated_sigint_preserves_uvicorn_force_exit(lifecycle, signal_handlers, monkeypatch):
    # Once mcp is imported, sse_starlette has wrapped uvicorn's Server.handle_exit to raise
    # a process-wide "server is exiting" flag that ends every SSE response at once. Keep
    # this test's exit from leaking into later SSE tests in the same process.
    from sse_starlette.sse import AppStatus

    monkeypatch.setattr(AppStatus, "should_exit", AppStatus.should_exit)
    handlers, _ = signal_handlers
    server = uvicorn.Server(uvicorn.Config(FastAPI()))
    handlers.update({signum: server.handle_exit for signum in handlers})
    with lifecycle.module.observe_signals():
        handlers[signal.SIGINT](signal.SIGINT, None)
        assert server.should_exit and not server.force_exit
        handlers[signal.SIGINT](signal.SIGINT, None)
        assert server.force_exit
    assert handlers[signal.SIGINT] == server.handle_exit
    assert len(lifecycle.events) == 2


def test_writer_failure_does_not_change_signal_behavior(lifecycle, signal_handlers):
    handlers, original = signal_handlers
    lifecycle.writer.record_event = Mock(side_effect=OSError("private-canary"))
    with lifecycle.module.observe_signals():
        handlers[signal.SIGTERM](signal.SIGTERM, None)
    original[signal.SIGTERM].assert_called_once_with(signal.SIGTERM, None)
    assert handlers == original


def test_signal_keeps_startup_ancestry_after_reparenting(lifecycle, signal_handlers):
    handlers, _ = signal_handlers
    startup = lifecycle.writer.process_snapshot.return_value.copy()
    with lifecycle.module.observe_signals():
        lifecycle.writer.process_snapshot.return_value = {"pid": 12345, "ppid": 1, "pgid": 12000}
        handlers[signal.SIGTERM](signal.SIGTERM, None)
    assert lifecycle.events[-1]["startup_process"] == startup
    assert lifecycle.events[-1]["signal_process"] == {"pid": 12345, "ppid": 1, "pgid": 12000}
    assert lifecycle.events[-1]["sender_pid"] == "unknown"


def test_snapshot_failure_does_not_prevent_signal_delivery(lifecycle, signal_handlers):
    handlers, original = signal_handlers
    lifecycle.writer.process_snapshot.side_effect = OSError("private-canary")
    with lifecycle.module.observe_signals():
        handlers[signal.SIGTERM](signal.SIGTERM, None)
    original[signal.SIGTERM].assert_called_once_with(signal.SIGTERM, None)
    assert lifecycle.events[-1]["signal_process"] == {"snapshot_error_type": "OSError"}
    assert "private-canary" not in repr(lifecycle.events)


def test_handler_exception_propagates_and_restores(lifecycle, signal_handlers):
    handlers, original = signal_handlers
    original[signal.SIGINT].side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt), lifecycle.module.observe_signals():
        handlers[signal.SIGINT](signal.SIGINT, None)
    assert handlers == original


def test_does_not_overwrite_new_owner_on_exit(lifecycle, signal_handlers):
    handlers, original = signal_handlers
    replacement = Mock()
    with lifecycle.module.observe_signals():
        handlers[signal.SIGTERM] = replacement
    assert handlers[signal.SIGTERM] is replacement
    assert handlers[signal.SIGINT] is original[signal.SIGINT]


def test_default_and_ignored_handlers_are_not_replaced(lifecycle, signal_handlers):
    handlers, _ = signal_handlers
    handlers.update({signal.SIGTERM: signal.SIG_DFL, signal.SIGINT: signal.SIG_IGN})
    with lifecycle.module.observe_signals():
        assert handlers == {signal.SIGTERM: signal.SIG_DFL, signal.SIGINT: signal.SIG_IGN}


def test_partial_signal_install_failure_preserves_existing_handlers(
    lifecycle, signal_handlers, monkeypatch,
):
    handlers, original = signal_handlers
    install = lifecycle.module.signal.signal

    def fail_interrupt(signum, handler):
        if signum == signal.SIGINT:
            raise ValueError("private-canary")
        return install(signum, handler)

    monkeypatch.setattr(lifecycle.module.signal, "signal", fail_interrupt)
    with lifecycle.module.observe_signals():
        handlers[signal.SIGTERM](signal.SIGTERM, None)
        assert handlers[signal.SIGINT] is original[signal.SIGINT]
    assert handlers == original
    assert lifecycle.events[0] == {
        "event": "api.signal.observer_failed", "signal": "SIGINT", "phase": "install",
        "exception_type": "ValueError",
    }


def test_worker_thread_does_not_install_signals(lifecycle, signal_handlers):
    handlers, original = signal_handlers
    observed = []

    def run():
        with lifecycle.module.observe_signals():
            observed.append(handlers == original)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(timeout=3)
    assert not thread.is_alive()
    assert observed == [True]


@pytest.fixture
def application(lifecycle, monkeypatch, tmp_path):
    from aiteam.api import debug_log

    monkeypatch.setattr(debug_log, "setup_debug_log", Mock())
    module = load_module("application_under_test", SOURCE / "api/app.py")
    calls = []
    # The default database URL is resolved once per process and kept, so an
    # environment override alone cannot isolate a later-loaded app module.
    # Point this module directly at the fixture database to avoid reusing an
    # engine held by another lifecycle test or a live API process.
    monkeypatch.setattr(module, "default_db_url", lambda: f"sqlite+aiosqlite:///{tmp_path / 'app.sqlite'}")

    async def initialize(app=None):
        calls.append("initialize")

    async def cleanup():
        calls.append("cleanup")

    monkeypatch.setattr(module, "init_dependencies", initialize)
    monkeypatch.setattr(module, "cleanup_dependencies", cleanup)
    monkeypatch.setattr(module, "_get_mcp_http_app", lambda: None)
    return module, calls


@pytest.mark.asyncio
async def test_api_reuses_its_selected_directory_until_lifespan_exit(application, monkeypatch, tmp_path):
    from aiteam import paths
    from aiteam.api import settings_file

    module, _ = application
    selected, later = tmp_path / "selected", tmp_path / "later"
    monkeypatch.setenv("AITEAM_DATA_DIR", str(selected))
    app = module.create_app()
    monkeypatch.setenv("AITEAM_DATA_DIR", str(later))
    with pytest.raises(RuntimeError, match="interrupted"):
        async with module.lifespan(app):
            # A request can run outside the lifespan task's context.
            path = await asyncio.get_running_loop().run_in_executor(None, settings_file.config_path)
            assert path.parent == selected
            raise RuntimeError("interrupted")
    assert paths.os_data_dir() == later


@pytest.mark.asyncio
@pytest.mark.parametrize("with_mcp", [False, True])
async def test_lifespan_boundaries_include_mcp_exit(lifecycle, application, monkeypatch, with_mcp):
    module, calls = application
    if with_mcp:
        @asynccontextmanager
        async def mcp_lifespan(app):
            calls.append("mcp_enter")
            yield
            assert lifecycle.events[-1]["event"] == "api.shutdown.begin"
            calls.append("mcp_exit")

        monkeypatch.setattr(module, "_get_mcp_http_app", lambda: SimpleNamespace(lifespan=mcp_lifespan))
    async with module.lifespan(FastAPI()):
        calls.append("request")
        assert lifecycle.events[-1]["event"] == "api.startup.complete"
    assert calls == (["mcp_enter"] if with_mcp else []) + ["initialize", "request", "cleanup"] + (
        ["mcp_exit"] if with_mcp else []
    )
    assert [event["event"] for event in lifecycle.events] == [
        "api.startup.begin", "api.service_lock.acquired", "api.startup.complete", "api.shutdown.begin",
        "api.shutdown.complete",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_what_a_start_leaves_in_memory_is_not_gone_through_again_while_serving(application, fails):
    """A full collection of it holds every request up; it is collected as ever once the service stopped."""
    module, _ = application
    of_the_start = [[]]
    with contextlib.suppress(RuntimeError):
        async with module.lifespan(FastAPI()):
            while_serving = [[]]
            collected = gc.get_objects()
            assert not any(each is of_the_start for each in collected)
            assert any(each is while_serving for each in collected)
            del collected
            if fails:
                raise RuntimeError
    assert any(each is of_the_start for each in gc.get_objects())


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["startup", "shutdown", "running"])
async def test_lifespan_failure_preserves_exception_without_message(
    lifecycle, application, monkeypatch, phase,
):
    module, _ = application
    error = OSError(5, "private-canary")

    async def fail(*_args):
        raise error

    if phase != "running":
        monkeypatch.setattr(module, "init_dependencies" if phase == "startup" else "cleanup_dependencies", fail)
    with pytest.raises(OSError) as caught:
        async with module.lifespan(FastAPI()):
            if phase == "running":
                raise error
    assert caught.value is error
    assert lifecycle.events[-1] == {
        "event": "api.lifecycle.failed", "phase": phase, "exception_type": "OSError",
        "startup_process": lifecycle.writer.process_snapshot.return_value,
    }
    assert "private-canary" not in repr(lifecycle.events)


@pytest.mark.asyncio
async def test_writer_failure_keeps_lifespan_order(lifecycle, application):
    module, calls = application
    lifecycle.writer.record_event = Mock(side_effect=OSError("private-canary"))
    async with module.lifespan(FastAPI()):
        calls.append("request")
    assert calls == ["initialize", "request", "cleanup"]


@pytest.mark.asyncio
async def test_shutdown_keeps_startup_ancestry(lifecycle, application):
    module, _ = application
    startup = lifecycle.writer.process_snapshot.return_value.copy()
    async with module.lifespan(FastAPI()):
        lifecycle.writer.process_snapshot.return_value = {"pid": 12345, "ppid": 1, "pgid": 12000}
    assert all(event["startup_process"] == startup for event in lifecycle.events)


def test_request_observers_are_outside_business_middleware(application):
    from fastapi.middleware.cors import CORSMiddleware

    from aiteam.api.local_boundary import LocalBoundaryMiddleware
    from aiteam.api.request_diagnostics import RequestDiagnosticsMiddleware
    from aiteam.api.request_ledger import CpuMeterMiddleware

    module, _ = application
    app = module.create_app()
    assert app.user_middleware[0].cls is CpuMeterMiddleware
    assert app.user_middleware[1].cls is RequestDiagnosticsMiddleware
    assert app.user_middleware[2].cls is LocalBoundaryMiddleware
    assert app.user_middleware[3].cls is CORSMiddleware


@pytest.fixture
def runtime_start(lifecycle, monkeypatch, tmp_path):
    from aiteam import runtime
    from aiteam.runtime import process, startup

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("AITEAM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AITEAM_API_URL", raising=False)
    monkeypatch.setattr(startup, "record_lifecycle_event", lifecycle.module.record_lifecycle_event)

    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]

    def spawn(*args, **kwargs):
        pytest.fail("The runtime must use the test's process boundary")

    monkeypatch.setattr(process, "spawn", spawn)

    def ensure(*, timeout=1):
        return runtime.ensure(capability="api", timeout=timeout, default_port=port)

    def ready(status, *_):
        # A real listener publishes its PID and creation time before the
        # launcher acknowledges it. Exercise the actual registry and lock.
        from aiteam.runtime import registry
        from aiteam.storage.local_service import hold_service_lock

        db = Path(status.db_path)
        owner.enter_context(hold_service_lock(db))
        observed = status.model_copy(update={"state": "running", "created_at": psutil.Process().create_time()})
        registry.publish_ready(db, observed)
        return observed

    with ExitStack() as owner:
        yield SimpleNamespace(ensure=ensure, process=process, startup=startup, port=port, ready=ready)


def _started(pid: int, *, returncode: int | None = None) -> Mock:
    """A stand-in for what process.spawn returns, held to that class's interface."""
    from aiteam.runtime import process

    child = Mock(spec=process.ServiceProcess, pid=pid, process=Mock(spec=psutil.Process, pid=pid))
    child.running.return_value = returncode is None
    child.release.return_value = returncode
    return child


@pytest.mark.parametrize("outcome", ["ready", "child_exited", "api_not_answering"])
def test_spawn_outcomes_are_recorded(lifecycle, runtime_start, monkeypatch, outcome):
    child = _started(os.getpid(), returncode=7 if outcome == "child_exited" else None)
    monkeypatch.setattr(runtime_start.process, "spawn", Mock(return_value=child))
    probe = runtime_start.ready if outcome == "ready" else lambda status, *_: status
    monkeypatch.setattr(runtime_start.startup, "probe", probe)
    status = runtime_start.ensure(timeout=0.3 if outcome == "api_not_answering" else 2)
    events = lifecycle.events
    assert [event["event"] for event in events[:2]] == [
        "api.autostart.spawn_attempt", "api.autostart.spawned",
    ]
    result = events[-1]
    assert result["event"] == ("api.autostart.ready" if outcome == "ready" else "api.autostart.failed")
    assert result["target_pid"] == child.pid == status.pid
    if outcome == "ready":
        assert status.ok and status.started
    else:
        assert not status.ok and not status.started
        assert result["reason"] == status.reason == outcome
    if outcome == "child_exited":
        assert result["returncode"] == 7
    child.release.assert_called()


def test_spawn_failure_does_not_log_exception_message(lifecycle, runtime_start, monkeypatch):
    spawn = Mock(side_effect=OSError(13, "private-canary"))
    monkeypatch.setattr(runtime_start.process, "spawn", spawn)
    status = runtime_start.ensure(timeout=2)
    assert not status.ok and status.reason == "spawn_error"
    failure = lifecycle.events[-1]
    assert failure["event"] == "api.autostart.failed"
    assert failure["port"] == runtime_start.port
    assert failure["reason"] == "spawn_error"
    assert failure["exception_type"] == "PermissionError"
    assert "private-canary" not in repr(lifecycle.events)
    assert "private-canary" not in status.message


def test_source_confirmation_failure_remains_visible_to_caller(lifecycle, runtime_start, monkeypatch):
    from aiteam.runtime import registry
    from aiteam.storage import local_service

    child = _started(12345)
    monkeypatch.setattr(runtime_start.process, "spawn", Mock(return_value=child))
    monkeypatch.setattr(local_service, "service_owner", lambda db: child.pid)
    monkeypatch.setattr(runtime_start.startup, "probe", lambda status, *_: status.model_copy(update={
        "state": "running",
    }))
    monkeypatch.setattr(registry, "save", Mock(side_effect=PermissionError("private-canary")))
    status = runtime_start.ensure(timeout=2)
    assert not status.ok and not status.started
    assert status.reason == "runtime_state_write_error"
    assert all(event["event"] != "api.autostart.ready" for event in lifecycle.events)
    assert "private-canary" not in repr(lifecycle.events)
    child.process.terminate.assert_not_called()
    child.process.kill.assert_not_called()


@pytest.mark.parametrize(("kill", "method", "signum"), [
    pytest.param(False, "terminate", signal.SIGTERM, id="terminate"),
    pytest.param(True, "kill", getattr(signal, "SIGKILL", signal.SIGTERM), id="kill"),
])
def test_internal_signals_are_logged_before_delivery(lifecycle, monkeypatch, kill, method, signum):
    from aiteam.runtime import termination

    monkeypatch.setattr(termination, "_record_event", lifecycle.module.record_lifecycle_event)
    process = Mock(pid=12345)

    def check_recorded_event():
        assert lifecycle.events == [{
            "event": "api.termination.requested", "target_pid": process.pid, "port": 43123,
            "reason": "explicit_restart", "signal": signum.name, "signal_number": int(signum),
        }]

    getattr(process, method).side_effect = check_recorded_event
    termination.signal_api_process(process, kill=kill, reason="explicit_restart", port=43123)
    assert process.method_calls == [(method, (), {})]


def test_manual_url_is_not_logged(lifecycle, monkeypatch):
    autostart = load_module("autostart_under_test", SOURCE / "mcp/_autostart.py")
    monkeypatch.setenv("AITEAM_API_URL", "https://private-canary:secret@example.test/?token=value")
    assert autostart._ensure_api_running().reason == "manual_api_url"
    assert lifecycle.events == [
        {"event": "api.autostart.begin"},
        {"event": "api.autostart.skipped", "reason": "manual_api_url"},
    ]


def test_writer_failure_does_not_prevent_autostart(lifecycle, runtime_start, monkeypatch):
    lifecycle.writer.record_event = Mock(side_effect=OSError("private-canary"))
    child = _started(os.getpid())
    monkeypatch.setattr(runtime_start.process, "spawn", Mock(return_value=child))
    monkeypatch.setattr(runtime_start.startup, "probe", runtime_start.ready)
    status = runtime_start.ensure(timeout=2)
    assert status.ok and status.started and status.pid == child.pid

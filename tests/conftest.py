"""AI Team OS — pytest 全局 fixtures."""

from __future__ import annotations

import asyncio
import atexit
import importlib.util
import os
import shutil
import signal
import sys
import tempfile
from pathlib import Path

from testlib import (  # standard library only: no aiteam import yet
    HOST_LOCATION_ENV,
    inherited_settings,
    runner_variables,
    unhurried,
)


# Session-wide isolation from the real OS data directory. This must run before
# the first aiteam import: many modules resolve ~/.claude/data/ai-team-os into
# module-level constants (DB URL, port file, log dirs), and create_app()
# attaches a file handler to ~/.claude/data/ai-team-os/debug.log. Child
# processes inherit the redirected HOME as well.
def _account_home() -> str:
    """Where a process without HOME (or USERPROFILE on Windows) resolves ~ to."""
    try:
        import pwd
    except ImportError:
        return os.path.expanduser("~")
    return pwd.getpwuid(os.getuid()).pw_dir


# Both the legacy and the neutral data directory (docs/config-dir-compat-design.md §2).
_REAL_DATA_DIRS = tuple(sorted({
    os.path.join(os.path.realpath(home), *parts)
    for home in (os.path.expanduser("~"), _account_home())
    for parts in ((".claude", "data", "ai-team-os"), (".aiteam",))
}))
_TEST_HOME = tempfile.mkdtemp(prefix="aiteam-test-home-")
os.environ["HOME"] = _TEST_HOME
if os.name == "nt":
    os.environ["USERPROFILE"] = _TEST_HOME
atexit.register(shutil.rmtree, _TEST_HOME, ignore_errors=True)

# CLAUDE_CONFIG_DIR and CODEX_HOME point at the developer's real Claude Code and
# Codex config, outside the redirected HOME; the launching session's variables
# (inbox socket and token, session id, entrypoint) tie child processes to the
# session running pytest. Drop both, so a run inside a Claude Code or Codex
# session behaves like one in a plain terminal or CI. The session list is the
# product's own (src/aiteam/session_env.py), loaded by path before any aiteam import.
for _name in HOST_LOCATION_ENV:
    os.environ.pop(_name, None)
# The redirected HOME is an installed machine: run time never creates the data
# directory (aiteam.paths), so give it one, the way an installer would.
os.makedirs(os.path.join(_TEST_HOME, ".aiteam"))
_session_env_spec = importlib.util.spec_from_file_location(
    "_aiteam_session_env", Path(__file__).resolve().parents[1] / "src" / "aiteam" / "session_env.py")
_session_env = importlib.util.module_from_spec(_session_env_spec)
_session_env_spec.loader.exec_module(_session_env)
_session_env.scrub_process_env()
# The caller's XDG base directories (they win over the redirected HOME) and AITEAM_* settings go
# the same way; the runner's own variables stay until each test runs (_hide_runner_variables).
for _name in inherited_settings(os.environ):
    del os.environ[_name]
# Git's repository-local environment (git rev-parse --local-env-vars) can
# redirect config, index and object writes even with cwd set to a test repo.
for _name in (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CONFIG",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
    "GIT_DIR",
    "GIT_GRAFT_FILE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_REPLACE_REF_BASE",
    "GIT_SHALLOW_FILE",
    "GIT_WORK_TREE",
):
    os.environ.pop(_name, None)
# Modules this process loads from the source tree (by import or by path) leave no bytecode
# beside them: the tree under test is only read. Child processes that run hooks from a
# temporary install still compile there, as the hosts do.
sys.dont_write_bytecode = True
# The uninstallers wait until running sessions have picked up a withdrawn registration
# (hook_versions.SETTLE_SECONDS, design §3.5 lifetime rule); the tests of that rule set their own.
os.environ["AITEAM_HOOK_SETTLE_SECONDS"] = "0"

_real_data_violations: list[str] = []
_PATH_EVENTS = frozenset({
    "os.mkdir", "os.remove", "os.rmdir", "os.rename", "os.truncate", "os.chmod",
    "os.chown", "os.link", "os.symlink", "os.utime", "shutil.rmtree", "shutil.copyfile",
    "shutil.move", "sqlite3.connect",
})
_SPAWN_EVENTS = frozenset({"subprocess.Popen", "os.posix_spawn", "os.exec"})


# The path section's own names: HOME is redirected by now.
from aiteam.paths import DEFAULT_API_PORT, is_loopback_host  # noqa: E402


def _live_api_ports() -> frozenset[int]:
    """The ports this machine's OS API may be on: the default, and any its port files name."""
    ports = {DEFAULT_API_PORT}
    for root in _REAL_DATA_DIRS:
        try:
            ports.add(int(Path(root, "api_port.txt").read_text(encoding="utf-8").strip()))
        except (OSError, ValueError):
            pass
    return frozenset(ports)


# A test that connects there talks to the developer's live service, which writes the real
# data dir; CI finds nothing listening. Ports a test server binds (0, ephemeral) are not these.
_LIVE_API_PORTS = _live_api_ports()


def _is_live_api(address) -> bool:
    """A connect target (host, port, ...) on this machine's API port, the host named any way."""
    return (isinstance(address, tuple) and len(address) >= 2 and isinstance(address[0], str)
            and address[1] in _LIVE_API_PORTS and is_loopback_host(address[0]))


def _in_real_data_dir(path) -> bool:
    if isinstance(path, int) or path is None:
        return False
    try:
        resolved = os.path.realpath(os.fsdecode(path))
    except (TypeError, ValueError):
        return False
    return any(resolved == root or resolved.startswith(root + os.sep) for root in _REAL_DATA_DIRS)


def _refuse(message: str) -> None:
    _real_data_violations.append(message)
    raise PermissionError(f"Test isolation: {message}")


def _guard_real_data_dir(event: str, args: tuple) -> None:
    """Refuse any test write into the real data dir, any child that would inherit it, and
    any connection to the live API (which writes it)."""
    if event == "socket.connect":
        if _is_live_api(args[1]):
            _refuse(f"connect to the live OS API at {args[1][0]}:{args[1][1]}")
    elif event == "open":
        path, mode, flags = args
        if mode is not None:
            writes = any(flag in str(mode) for flag in "wax+")
        else:
            writes = bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC))
        if writes and _in_real_data_dir(path):
            _refuse(f"open({os.fsdecode(path)!r}, {mode or flags!r})")
    elif event in _PATH_EVENTS:
        # copyfile only reads its source; every other event mutates each path it names.
        for path in args[1:2] if event == "shutil.copyfile" else args[:2]:
            if isinstance(path, (str, bytes, os.PathLike)) and _in_real_data_dir(path):
                _refuse(f"{event}({os.fsdecode(path)!r})")
    elif event in _SPAWN_EVENTS:
        env = args[-1]
        if env is None:
            return
        home = env.get("HOME", env.get(b"HOME")) if hasattr(env, "get") else None
        # A child without HOME falls back to the passwd entry, i.e. the real home.
        effective = os.fsdecode(home) if home else _account_home()
        if any(_in_real_data_dir(os.path.join(effective, *parts))
               for parts in ((".claude", "data", "ai-team-os"), (".aiteam",))):
            _refuse(f"{event} with HOME={effective!r}: {str(args[1])[:200]}")


sys.addaudithook(_guard_real_data_dir)

import child_processes  # noqa: E402
import hard_timeout  # noqa: E402
import id_length_guard  # noqa: E402
import migrated_database  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402

from aiteam.storage.connection import close_db  # noqa: E402
from aiteam.storage.repository import StorageRepository  # noqa: E402


@pytest.fixture()
def isolation_refusals() -> list[str]:
    """The guard's record of refused accesses, for a test that provokes one on purpose and takes it back."""
    return _real_data_violations


@pytest.fixture(autouse=True)
def _hide_runner_variables(monkeypatch):
    """The scheduler's variables for the runner (testlib.runner_variables) are gone while the test
    runs, so neither the test nor a process it starts (a pytest of its own) acts on them."""
    for name in runner_variables(os.environ):
        monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def _fail_on_real_data_access():
    """Turn a refused real-data access into a test failure even if the caller swallowed it."""
    seen = len(_real_data_violations)
    yield
    if len(_real_data_violations) > seen:
        pytest.fail("Touched the real OS data dir:\n" + "\n".join(_real_data_violations[seen:]),
                    pytrace=False)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem):
    """Fail the test that leaves sse_starlette's process-wide exit flag set.

    Once mcp is imported, sse_starlette wraps uvicorn's Server.handle_exit to set
    AppStatus.should_exit, and every SSE response in the process then ends at once.
    Left set, it fails some later SSE test in the same worker instead of this one.
    Checked here, after every fixture of the test (monkeypatch included) is undone.
    """
    result = yield
    sse = sys.modules.get("sse_starlette.sse")
    if sse is not None and sse.AppStatus.should_exit:
        sse.AppStatus.should_exit = False  # keep the damage to this test
        pytest.fail(f"{item.nodeid} left sse_starlette's AppStatus.should_exit set; "
                    "every later SSE response in this process would end at once", pytrace=False)
    return result


def pytest_sessionfinish(session, exitstatus):
    # Catches accesses made at import/collection time or from background threads.
    workeroutput = getattr(session.config, "workeroutput", None)
    if workeroutput is not None:
        # An xdist worker: only the controller sets the run's exit status and prints
        # the summary, so hand the refused accesses over to it.
        workeroutput["real_data_violations"] = list(_real_data_violations)
    if _real_data_violations:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    """xdist controller: a worker's refused accesses fail this run as well."""
    _real_data_violations.extend(getattr(node, "workeroutput", {}).get("real_data_violations", []))


def pytest_terminal_summary(terminalreporter):
    if _real_data_violations:
        terminalreporter.section("real OS data dir access (refused)", red=True)
        for line in dict.fromkeys(_real_data_violations):
            terminalreporter.line(line)


def pytest_addoption(parser, pluginmanager):
    # Registered here rather than in pytest_configure, so its ini option exists for -o to set.
    pluginmanager.register(hard_timeout, "hard-timeout")
    # And this one marks the run before xdist starts a worker (tests/child_processes.py).
    pluginmanager.register(child_processes, "child-processes")
    pluginmanager.register(migrated_database, "migrated-database")


def pytest_configure(config):
    config.pluginmanager.register(id_length_guard, "id-length-guard")
    # An external kill (runner or agent-tool timeout) sends SIGTERM, which by default
    # ends Python without unwinding. Raise instead so context managers and fixture
    # teardown still reap spawned processes.
    def _interrupt(signum, frame):
        raise KeyboardInterrupt(f"signal {signum}")

    signal.signal(signal.SIGTERM, _interrupt)


@pytest.fixture(autouse=True)
def _ensure_event_loop():
    """为同步测试兜底一个可用 event loop（Python 3.12 + pytest-asyncio）.

    pytest-asyncio 在 async 测试结束后会关闭并清除 MainThread 的 loop，
    之后排队的同步测试再调旧式 asyncio.get_event_loop().run_until_complete
    会 RuntimeError（单独跑通过、全量跑报错的测试间污染）。
    """
    try:
        closed = asyncio.get_event_loop().is_closed()
    except RuntimeError:
        closed = True
    if closed:
        asyncio.set_event_loop(asyncio.new_event_loop())
    yield


_USER_NOTICE_PATH = Path(__file__).resolve().parents[1] / "plugin" / "hooks" / "user_notice.py"


@pytest.fixture(autouse=True)
def _isolate_user_notice(tmp_path_factory, monkeypatch):
    """Hooks run in-process write the user-notice ledger; keep it off the real HOME.

    Every hook loads the shared module as sys.modules["user_notice"]. Pin that
    module to a per-test state directory, reset its per-run latches (one output
    document per hook run, the last fetch failure), and never let it reach the
    real service on the default port.
    """
    module = sys.modules.get("user_notice")
    if module is None:
        spec = importlib.util.spec_from_file_location("user_notice", _USER_NOTICE_PATH)
        module = importlib.util.module_from_spec(spec)
        sys.modules["user_notice"] = module
        spec.loader.exec_module(module)
    monkeypatch.setattr(module, "STATE_DIR_OVERRIDE", str(tmp_path_factory.mktemp("notice-state")))
    monkeypatch.setattr(module, "_WROTE_DOCUMENT", False)
    monkeypatch.setattr(module, "_LAST_FAILURE", "")
    # Without an explicit AITEAM_API_URL the module would fall back to port 8000,
    # which on a developer machine is the real OS service. Refuse instead.
    monkeypatch.setattr(module, "api_url", lambda: os.environ.get("AITEAM_API_URL") or "http://127.0.0.1:9")
    yield


@pytest.fixture(autouse=True)
def _no_price_table_download(monkeypatch):
    """An account page read in a test may start the price catalog refresh; it never
    reaches the network. Tests of the refresh stub or restore the child themselves."""
    from contextlib import asynccontextmanager

    from aiteam.one_shot_child import OneShotChildError
    from aiteam.services import pricing_refresh

    @asynccontextmanager
    async def refuse():
        raise OneShotChildError("tests do not download the price table", kind="start")
        yield  # pragma: no cover - an async generator that never yields

    monkeypatch.setattr(pricing_refresh, "_start_child", refuse)
    yield


@pytest.fixture(autouse=True)
def _unhurried(request, monkeypatch):
    """Every test runs without production's time limits (testlib.unhurried), unless it asks
    for ``production_limits``: a busy machine runs them out and changes the answer."""
    if "production_limits" not in request.fixturenames:
        unhurried(monkeypatch)
    yield


@pytest.fixture()
def production_limits() -> None:
    """Run this test with production's time limits, in the test process and in the hooks it
    starts: ask for it in a test of such a limit (see testlib.unhurried)."""


@pytest.fixture()
def public_release(monkeypatch) -> None:
    """Run as an older public release, which is told about newer ones. The checkout may be a beta, which is not."""
    monkeypatch.setattr("aiteam.__version__", "1.14.0")


@pytest.fixture()
def tmp_project_dir(tmp_path: Path) -> Path:
    """创建临时目录作为项目目录."""
    project_dir = tmp_path / "test-project"
    project_dir.mkdir()
    aiteam_dir = project_dir / ".aiteam"
    aiteam_dir.mkdir()
    return project_dir


@pytest_asyncio.fixture()
async def db_repository(migrated_db_url) -> StorageRepository:
    """A StorageRepository on this test's own migrated database (tests/migrated_database.py)."""
    repo = StorageRepository(db_url=migrated_db_url)
    await repo.init_db()
    yield repo  # type: ignore[misc]
    await close_db()

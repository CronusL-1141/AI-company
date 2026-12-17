"""The service lock and the service record beside a database (aiteam.storage.local_service).

The lock is held by a real child process: what matters is how another process sees
it. The record is read back from the file, as a launcher in another process reads it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from aiteam.file_lock import try_lock
from aiteam.storage import local_service
from aiteam.storage.local_service import (
    ServiceLockHeld,
    ServiceRecordUnreadable,
    hold_service_lock,
    publish_address,
    published_address,
    service_lock_path,
    service_owner,
    service_record_path,
    service_running,
)

SOURCE = Path(__file__).resolve().parents[3] / "src"

# Holds the lock until stdin closes; says "held" once it has it.
_HOLDER = (
    "import sys\n"
    "from pathlib import Path\n"
    "from aiteam.storage.local_service import hold_service_lock\n"
    "with hold_service_lock(Path(sys.argv[1])):\n"
    "    print('held', flush=True)\n"
    "    sys.stdin.read()\n"
)


@pytest.fixture
def holder(tmp_path):
    """A child process holding the service lock of tmp_path/aiteam.db."""
    database = tmp_path / "aiteam.db"
    child = subprocess.Popen([sys.executable, "-c", _HOLDER, str(database)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True, env={**os.environ, "PYTHONPATH": str(SOURCE)})
    try:
        assert child.stdout.readline().strip() == "held"
        yield database, child
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(10)


def test_a_second_process_is_refused_and_named_while_the_holder_lives(holder):
    database, child = holder
    assert service_running(database)
    assert service_owner(database) == child.pid
    with pytest.raises(ServiceLockHeld) as refused:
        with hold_service_lock(database):
            pytest.fail("got the lock another process holds")
    assert refused.value.holder == child.pid
    assert f"进程 {child.pid}" in str(refused.value)


def test_the_lock_goes_with_the_process(holder):
    database, child = holder
    child.kill()
    child.wait(10)
    assert not service_running(database)
    with hold_service_lock(database):
        assert service_running(database)  # any holder counts, this process too
    assert not service_running(database)


def test_a_client_probe_never_makes_a_starting_service_give_up(tmp_path):
    """A probe holds the lock shared for an instant; a start in that instant waits it out."""
    database = tmp_path / "aiteam.db"
    probe = os.open(service_lock_path(database), os.O_RDWR | os.O_CREAT)
    assert try_lock(probe, exclusive=False)
    threading.Timer(0.2, os.close, (probe,)).start()  # a probe stalled 0.2s, far longer than a real one
    with hold_service_lock(database):
        pass


def test_a_start_gives_up_when_the_holder_outlasts_the_patience(holder, monkeypatch):
    database, _ = holder
    monkeypatch.setattr(local_service, "LOCK_PATIENCE_S", 0.3)
    began = time.monotonic()
    with pytest.raises(ServiceLockHeld):
        with hold_service_lock(database):
            pass
    assert 0.3 <= time.monotonic() - began < 5


def test_no_lock_file_means_no_service(tmp_path):
    assert not service_running(tmp_path / "aiteam.db")
    assert not service_lock_path(tmp_path / "aiteam.db").exists()


def test_lock_and_record_sit_beside_the_real_database(tmp_path):
    """Reached through a linked directory, the files are the database's own directory's."""
    real = tmp_path / "data"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    database = tmp_path / "link" / "aiteam.db"
    assert service_lock_path(database) == real.resolve() / "aiteam.db.service.lock"
    assert service_record_path(database) == real.resolve() / "api-runtime.json"


def test_a_published_address_is_read_back_and_keeps_what_others_wrote(tmp_path):
    database = tmp_path / "aiteam.db"
    record = service_record_path(database)
    record.write_text(json.dumps({"other.db": {"url": "http://127.0.0.1:9100", "port": 9100},
                                  "aiteam.db": {"manager": "center"}}), encoding="utf-8")
    assert published_address(database) is None  # an entry, but no service published an address
    publish_address(database, "http://127.0.0.1:8123")
    assert published_address(database) == "http://127.0.0.1:8123"
    stored = json.loads(record.read_text(encoding="utf-8"))
    assert stored["aiteam.db"] == {"manager": "center", "url": "http://127.0.0.1:8123", "port": 8123,
                                   "pid": os.getpid()}
    assert stored["other.db"] == {"url": "http://127.0.0.1:9100", "port": 9100}
    assert published_address(tmp_path / "other.db") == "http://127.0.0.1:9100"


def test_never_published_is_none_and_an_unreadable_record_is_not(tmp_path):
    database = tmp_path / "aiteam.db"
    assert published_address(database) is None
    service_record_path(database).write_text("{not json", encoding="utf-8")
    with pytest.raises(ServiceRecordUnreadable):
        published_address(database)
    with pytest.raises(ServiceRecordUnreadable):
        publish_address(database, "http://127.0.0.1:8123")  # what it cannot read, it does not overwrite
    assert service_record_path(database).read_text(encoding="utf-8") == "{not json"


@pytest.mark.parametrize("entry", [{"url": 8123}, {"url": ""}, "http://127.0.0.1:8123"],
                         ids=["number", "empty", "bare"])
def test_a_malformed_entry_is_unreadable_not_absent(tmp_path, entry):
    database = tmp_path / "aiteam.db"
    service_record_path(database).write_text(json.dumps({"aiteam.db": entry}), encoding="utf-8")
    with pytest.raises(ServiceRecordUnreadable):
        published_address(database)


def test_a_conflicting_record_cannot_be_read_or_overwritten(tmp_path):
    database = tmp_path / "aiteam.db"
    record = service_record_path(database)
    malformed = json.dumps({"aiteam.db": {"url": "http://127.0.0.1:8123", "port": 9123}})
    record.write_text(malformed, encoding="utf-8")
    with pytest.raises(ServiceRecordUnreadable):
        published_address(database)
    with pytest.raises(ServiceRecordUnreadable):
        publish_address(database, "http://127.0.0.1:9123")
    assert record.read_text(encoding="utf-8") == malformed


def test_the_record_serializes_concurrent_updates_to_two_databases(tmp_path):
    databases = (tmp_path / "first.db", tmp_path / "second.db")
    count = 48
    ready = threading.Barrier(count)

    def change(index):
        database = databases[index % len(databases)]
        ready.wait(timeout=10)
        local_service.update_service_record(database, lambda previous: {**(previous or {}), str(index): index})

    with ThreadPoolExecutor(max_workers=count) as workers:
        list(workers.map(change, range(count)))

    for offset, database in enumerate(databases):
        assert local_service.read_service_record(database) == {str(index): index for index in range(offset, count, 2)}

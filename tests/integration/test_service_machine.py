"""Verify that the shared-service fixture's CLI stays on its temporary machine."""

import json
import os
from pathlib import Path

import pytest

from tests.integration.service_machine import SOURCE
from tests.integration.service_machine import machine as machine  # noqa: F401 - pytest fixture

pytestmark = pytest.mark.skipif(os.name != "posix", reason="shared-service fixture uses POSIX process controls")


def test_restart_preflight_uses_machine_port_before_address_publication(machine):
    assert machine.port_file() is None
    assert not machine.service_record.exists()

    result = machine.cli("service", "restart", "--force", "--dry-run", "--json")

    assert result.returncode == 0, (result.stdout, result.stderr)
    outcome = json.loads(result.stdout)
    assert outcome["url"] == machine.url
    assert outcome["db_path"] == str(machine.database)
    assert Path(outcome["detail"]["source_file"]) == SOURCE / "aiteam/api/app.py"

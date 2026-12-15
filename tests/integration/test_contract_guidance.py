"""The service identifies the outdated installation through real HTTP and MCP connections."""

import json
import os
import subprocess
import sys

import pytest

import aiteam
from aiteam.paths import API_CONTRACT, CONTRACT_HEADER
from tests.integration.service_machine import HELPER, ROOT, RUNTIME, StdioMCP, http, other_install
from tests.integration.service_machine import machine as machine  # noqa: F401 - pytest fixture

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")


def _install(root, version, *, generation=API_CONTRACT, oldest_client=1):
    source = other_install(root, version)
    changes = {
        "hooks/hook_core.py": (f"API_CONTRACT = {API_CONTRACT}", f"API_CONTRACT = {generation}"),
        "api/contract.py": ("OLDEST_CLIENT_CONTRACT = 1", f"OLDEST_CLIENT_CONTRACT = {oldest_client}"),
    }
    for name, (original, replacement) in changes.items():
        file = source / "aiteam" / name
        contents = file.read_text()
        assert original in contents
        file.write_text(contents.replace(original, replacement, 1))
    return source


@pytest.mark.parametrize("outdated", ["client", "service"])
def test_actual_http_and_stdio_refusals_identify_the_installation_to_update(machine, tmp_path, outdated):
    # Given two different source installations with one outside the service's accepted window
    service_is_new = outdated == "client"
    service_generation = API_CONTRACT + int(service_is_new)
    client_generation = API_CONTRACT + int(not service_is_new)
    service_version = "1.9.3" if service_is_new else "1.9.1"
    service_source = _install(tmp_path / "service source", service_version, generation=service_generation,
                              oldest_client=service_generation if service_is_new else 1)
    client_source = _install(tmp_path / "client source", "1.9.2", generation=client_generation)
    running = machine.start_api(source=service_source)
    health = machine.wait_answering()

    # When an HTTP caller provides only its interface generation and the local MCP sends a tool call
    status, refusal = http(machine.port, "/api/teams", {CONTRACT_HEADER: str(client_generation)})
    stdio = StdioMCP(machine, "tmp-guest", source=client_source, env={"AITEAM_API_URL": machine.url})
    try:
        stdio.initialize()
        tool = stdio.call_tool("task_status", {"task_id": "T-missing"})
    finally:
        stdio.close()

    # Then both report which side is too old, and only the MCP can name its own installation
    assert status == 426 and refusal["update"] == outdated
    assert refusal["provider"] == health["provider"]
    assert health["version"] in refusal["detail"] and "源码安装" in refusal["detail"]
    assert str(service_source) in refusal["detail"]
    assert "1.9.2" not in refusal["detail"] and str(client_source) not in refusal["detail"]
    assert tool["_error_category"] == "contract_mismatch"
    assert str(service_source) in tool["hint"] and str(client_source) in tool["hint"]
    assert "1.9.2" in tool["hint"]
    if service_is_new:
        assert f"pip install -e '{client_source.parent}'" in tool["hint"]
        assert "pip install" not in refusal["detail"]
    else:
        assert f"pip install -e '{service_source.parent}'" in refusal["detail"]
        assert f"pip install -e '{client_source.parent}'" not in tool["hint"]
    cli = subprocess.run([sys.executable, "-m", "aiteam", "service", "status", "--json"],
                         cwd=tmp_path, capture_output=True, text=True, timeout=60,
                         env={**machine.env("tmp-status", pythonpath=client_source), "AITEAM_API_URL": machine.url})
    assert cli.returncode == 1 and not cli.stderr
    status_result = json.loads(cli.stdout)
    assert status_result["version"] == service_version
    assert status_result["detail"]["update"] == outdated
    assert status_result["detail"]["contract_compatible"] is False
    assert http(machine.port, "/api/teams", {CONTRACT_HEADER: str(service_generation)})[0] == 200
    assert machine.api_processes() == machine.listeners() == {running.pid}


def _run_helper(machine, helper, *args):
    return subprocess.run(
        [sys.executable, "-I", "-S", str(helper), "--api-url", machine.url, *args],
        cwd=machine.root, env={**machine.env("tmp-codex"), "AITEAM_API_URL": machine.url},
        capture_output=True, text=True, timeout=60,
    )


def test_runtime_success_does_not_hide_the_copied_http_helper_own_refusal(machine, tmp_path):
    # Given a service that accepts this runtime, and a copied Codex helper from an older generation
    running = machine.start_api()
    health = machine.wait_answering()
    codex_home = machine.home / ".codex"
    old_helper = codex_home / "bin" / "aiteam-http-headers.py"
    old_helper.parent.mkdir(parents=True)
    (codex_home / "config.toml").touch()
    contents = HELPER.read_text()
    old_helper.write_text(contents.replace(f'_CONTRACT = "{API_CONTRACT}"',
                                           f'_CONTRACT = "{health["contract"]["oldest_client"] - 1}"', 1))

    # When the configured helper starts a connection through the real source runtime
    result = _run_helper(machine, old_helper, "--runtime-script", str(RUNTIME),
                         "--runtime-dir", str(tmp_path / "codex-runtime"))

    # Then it surfaces its own refusal and points to the update for the configured Codex adapter
    assert result.returncode == 1 and not result.stdout
    assert "客户端" in result.stderr and health["version"] in result.stderr
    assert str(old_helper) in result.stderr
    assert "先更新" in result.stderr
    assert str(ROOT / "scripts" / "codex_adapter.py") in result.stderr and " update" in result.stderr
    assert "--codex-home" in result.stderr and str(codex_home) in result.stderr
    assert " start" not in result.stderr
    assert machine.api_processes() == machine.listeners() == {running.pid}


def test_different_install_versions_with_the_same_contract_need_no_update(machine, tmp_path):
    # Given a different source installation speaking the same interface generation
    service = _install(tmp_path / "another source", "1.9.1")
    running = machine.start_api(source=service)
    health = machine.wait_answering()
    machine.register(machine.port)

    # When a client connects and the user asks the CLI for status
    helper = _run_helper(machine, HELPER)
    status = machine.cli("service", "status")
    structured = machine.cli("service", "status", "--json")

    # Then the connection succeeds quietly and status explains both versions and compatibility
    assert not helper.returncode and not helper.stderr
    assert json.loads(helper.stdout)[CONTRACT_HEADER] == str(API_CONTRACT)
    assert status.returncode == 0 and not status.stderr
    assert health["version"] in status.stdout and aiteam.__version__ in status.stdout
    assert "源码安装" in status.stdout and str(service) in status.stdout
    assert "接口兼容" in status.stdout and "更新" not in status.stdout
    assert structured.returncode == 0 and not structured.stderr
    details = json.loads(structured.stdout)["detail"]
    assert details["client_version"] == aiteam.__version__
    assert details["client_contract"] == API_CONTRACT
    assert details["contract_compatible"] is True and details["contract"] == health["contract"]
    assert machine.api_processes() == machine.listeners() == {running.pid}

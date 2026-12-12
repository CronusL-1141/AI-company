import json
import subprocess
import sys
from pathlib import Path, PureWindowsPath
from urllib.parse import unquote

import pytest

from desktop.probes.windows import probe

FIXTURE = Path(probe.__file__).with_name("fixture.py")


def test_direct_helper_configuration_round_trips_a_custom_root(tmp_path):
    config_root = tmp_path / "Codex 自选 配置"
    config_root.mkdir()
    helper = PureWindowsPath(r"C:\应用 中文\O'Neil 工具\b0-headers.exe")
    (config_root / "config.toml").write_text(probe.helper_config(helper), encoding="utf-8")

    assert probe.read_helper_executable(config_root) == helper


@pytest.mark.parametrize("cwd_name", ["项目 A 中文", "项目 B 中文"])
def test_fixture_helper_emits_only_the_encoded_connection_cwd(tmp_path, cwd_name):
    cwd = tmp_path / cwd_name
    cwd.mkdir()
    result = subprocess.run([sys.executable, "-I", "-S", str(FIXTURE), "headers"],
                            cwd=cwd, capture_output=True, timeout=5, check=False)

    assert result.returncode == 0
    assert result.stderr == b""
    assert len(result.stdout.splitlines()) == 1
    headers = json.loads(result.stdout)
    assert list(headers) == ["X-Aiteam-Project-Dir"]
    assert Path(unquote(headers["X-Aiteam-Project-Dir"])) == cwd.resolve()
    assert b"%E9%A1%B9%E7%9B%AE%20" in result.stdout


def test_non_executable_helper_configuration_is_rejected(tmp_path):
    (tmp_path / "config.toml").write_text(
        '[mcp_servers.b0-windows]\n'
        "http_headers_helper = 'cmd.exe /c fixture.bat'\n"
        "http_headers_helper_env_vars = []\n", encoding="utf-8",
    )

    with pytest.raises(ValueError, match="absolute .exe path"):
        probe.read_helper_executable(tmp_path)

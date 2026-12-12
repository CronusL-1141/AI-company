import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from desktop.probes.windows import probe


@pytest.fixture
def installation(tmp_path):
    install = tmp_path / "安装 中文 O'Neil"
    install.mkdir()
    source = Path(probe.__file__).parent
    for name in ("fixture.py", "probe.py"):
        shutil.copyfile(source / name, install / name)
    return install


@pytest.mark.parametrize("mode", ["open-session", "manual-session"])
def test_fixed_id_starts_the_fixture_in_its_project_with_one_payload_arg(installation, tmp_path, mode):
    project = tmp_path / "项目 中文 空格"
    project.mkdir()
    prompt = '工作内容\n"引号" & | %PATH% $(仅作文本) ;\n尾行\\\n'
    (installation / "case.json").write_text(
        json.dumps({"prompt": prompt, "project": str(project)}), encoding="utf-8",
    )
    (installation / "release").touch()

    result = subprocess.run([sys.executable, "-I", "-S", str(installation / "fixture.py"), mode, probe.LAUNCH_ID],
                            cwd=tmp_path, input=b"B0 stdin\n", capture_output=True, timeout=10, check=False)

    assert result.returncode == 0
    assert result.stdout.splitlines() == ([b"B0 stdout"] if mode == "manual-session" else
                                         [b"B0 stdout", b"B0 stdout after release"])
    assert result.stderr.splitlines() == ([b"B0 stderr"] if mode == "manual-session" else
                                         [b"B0 stderr", b"B0 stderr after release"])
    opened = json.loads((installation / "opened.json").read_text(encoding="utf-8"))
    payload = json.loads((installation / "payload.json").read_text(encoding="utf-8"))
    finished = json.loads((installation / "finished.json").read_text(encoding="utf-8"))
    assert opened["id"] == "8197d536-4b4d-48a1-977c-6cc605be1184"
    assert Path(payload["cwd"]) == project.resolve()
    assert payload["argv"] == [prompt]
    assert payload["tty"] == [False, False, False]
    assert finished == {
        "pid": opened["payload_pid"], "stdin": "B0 stdin" if mode == "manual-session" else None,
        "tty": [False, False, False],
    }


def test_expired_or_unknown_fixture_id_never_starts_a_payload(installation):
    result = subprocess.run([
        sys.executable, "-I", "-S", str(installation / "fixture.py"),
        "manual-session", "00000000-0000-4000-a000-000000000000",
    ], capture_output=True, timeout=5, check=False)

    assert result.returncode == 2
    assert not result.stdout
    assert b"unknown B0 launch id" in result.stderr
    assert not list(installation.glob("*.json"))

"""Run disposable helper and console probes on an isolated Windows x64 desktop."""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

from probe import LAUNCH_ID, helper_config, read_helper_executable
from win32 import desktop_available, wait_for_exit

SOURCE = Path(__file__).resolve().parent
PROMPT = 'B0 工作替身\n"引号" & | %PATH% $(仅作文本) ;\n尾行\\\n'
CONSOLE_BUDGET = 20


@dataclass(frozen=True)
class Sandbox:
    root: Path
    install: Path
    project: Path


def write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False) + "\n", encoding="utf-8")


def require(condition: bool, explanation: str) -> None:
    if not condition:
        raise RuntimeError(explanation)


def sandbox(root: Path) -> Sandbox:
    install = root / "安装 中文 O'Neil"
    project = root / "项目 中文 空格"
    install.mkdir()
    project.mkdir()
    compiler = shutil.which("cl.exe")
    require(compiler is not None, "cl.exe is unavailable. Use an x64 Developer PowerShell.")
    shutil.copyfile(SOURCE / "native_entry.c", root / "native_entry.c")
    build = subprocess.run([compiler, "/nologo", "/W4", "/WX", "/utf-8", "/Feb0-entry.exe", "native_entry.c"],
                           cwd=root, capture_output=True, timeout=30, check=False)
    require(build.returncode == 0, build.stdout.decode(errors="replace") + build.stderr.decode(errors="replace"))
    for role in ("headers", "host", "cli", "job", "failed"):
        shutil.copyfile(root / "b0-entry.exe", install / f"b0-{role}.exe")
    for name in ("probe.py", "fixture.py", "win32.py"):
        shutil.copyfile(SOURCE / name, install / name)
    (install / "python-path.txt").write_text(sys.executable, encoding="utf-16-le")
    return Sandbox(root, install, project)


def check_helper(box: Sandbox) -> dict:
    config_root = box.root / "Codex 自选 配置"
    config_root.mkdir()
    helper = box.install / "b0-headers.exe"
    (config_root / "config.toml").write_text(helper_config(helper), encoding="utf-8")
    executable = str(read_helper_executable(config_root))
    other_project = box.root / "第二 工作目录"
    other_project.mkdir()
    for cwd in (box.project, other_project):
        result = subprocess.run([executable], executable=executable, cwd=cwd, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=10, check=False)
        require(result.returncode == 0 and not result.stderr, f"helper failed: {result.stderr!r}")
        require(len(result.stdout.splitlines()) == 1, "helper must emit exactly one JSON line")
        headers = json.loads(result.stdout)
        require(set(headers) == {"X-Aiteam-Project-Dir"}, "unexpected helper headers")
        require(Path(unquote(headers["X-Aiteam-Project-Dir"])) == cwd, "helper returned the wrong connection cwd")
    bad_argv = subprocess.run([executable, "unexpected"], cwd=box.project, capture_output=True, timeout=10, check=False)
    require(bad_argv.returncode == 2 and not bad_argv.stdout and b"validate fixture arguments" in bad_argv.stderr,
            "invalid helper arguments did not produce a stderr-only error")
    helper.unlink()
    try:
        subprocess.run([executable], executable=executable, cwd=box.project,
                       capture_output=True, timeout=10, check=False)
    except FileNotFoundError:
        return {"status": "passed", "cwd_cases": 2, "invalid_argv_exit": 2, "missing_executable": True}
    raise RuntimeError("missing helper unexpectedly started")


def poll_json(path: Path, seconds: float) -> dict | None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
        time.sleep(0.05)
    return None


def check_payload(box: Sandbox, *, tty: bool) -> dict:
    payload = poll_json(box.install / "payload.json", CONSOLE_BUDGET)
    if payload is None:
        raise TimeoutError("no payload observed before the console budget expired")
    opened = poll_json(box.install / "opened.json", 1)
    require(opened is not None and opened["id"] == LAUNCH_ID, "no matching open-session fixture started")
    require(Path(payload["cwd"]) == box.project, "payload started in the wrong directory")
    require(payload["argv"] == [PROMPT], "payload text did not arrive as one argument")
    require(payload["tty"] == [tty, tty, tty], "unexpected stdin, stdout or stderr attachment")
    return opened


def check_manual(box: Sandbox, outcome: dict) -> dict:
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    command = outcome["command"]
    require(len(command.splitlines()) == 1 and command.endswith(LAUNCH_ID), "manual command changed the launch id")
    (box.install / "release").touch()
    result = subprocess.run([str(powershell), "-NoProfile", "-NonInteractive", "-Command", f"$input | {command}"],
                            cwd=box.root, input=b"B0 stdin\r\n", capture_output=True, timeout=10, check=False)
    require(result.returncode == 0, f"manual command failed: {result.stderr!r}")
    require(b"B0 stdout" in result.stdout and b"B0 stderr" in result.stderr, "manual output streams were mixed or lost")
    check_payload(box, tty=False)
    done = poll_json(box.install / "finished.json", 1)
    require(done is not None and done["stdin"] == "B0 stdin", "manually attached stdin did not reach the payload")
    return {**outcome, "manual_executed": True}


def check_survival(box: Sandbox, case: str, job: bool, outcome: dict, parent: subprocess.Popen) -> dict:
    expected = "wt" if case == "wt" else "console"
    attempts = ["wt", "console"] if case == "missing-wt" else [expected]
    actual = (outcome["status"], outcome["method"], outcome["attempts"])
    require(actual == ("accepted", expected, attempts), f"unexpected launch outcome: {outcome}")
    try:
        opened = check_payload(box, tty=True)
    except TimeoutError as error:
        return {**outcome, "status": "unknown", "reason": str(error)}
    finished = box.install / "finished.json"
    require(not finished.exists(), "payload exited before stopping its launcher")
    parent.kill()
    parent.wait(timeout=5)
    require(wait_for_exit(outcome["pid"], 5), "stand-in API is still running")
    (box.install / "release").touch()
    done = poll_json(finished, 5)
    survived = done is not None and done["pid"] == opened["payload_pid"] and done["tty"] == [True, True, True]
    require(wait_for_exit(opened["entry_pid"], 5), "console fixture did not exit after release")
    return {**outcome, "eligible_after_stop": survived, "job_kill_on_close": job}


def check_launcher_failure(box: Sandbox, outcome: dict) -> dict:
    exited = poll_json(box.install / "launcher-exit.json", 5)
    require(outcome["status"] == "accepted" and outcome["attempts"] == ["wt"], f"unexpected outcome: {outcome}")
    require(exited is not None and exited["returncode"] == 2, "expected the created fixture to exit with code 2")
    require(not (box.install / "opened.json").exists(), "a second launch attempt reached the terminal fixture")
    return {**outcome, "status": "failed", "launcher_exit": exited["returncode"]}


def check_console(box: Sandbox, case: str, job: bool) -> dict:

    desktop = desktop_available()
    requires_desktop = case != "no-desktop"
    if desktop != requires_desktop:
        return {"status": "unavailable", "desktop_detected": desktop, "case": case}
    wt = shutil.which("wt.exe") if case == "wt" else None
    if case == "wt" and wt is None:
        return {"status": "unavailable", "reason": "wt.exe not found"}
    if case == "missing-wt":
        wt = str(box.root / "absent" / "wt.exe")
    if case == "launcher-failed":
        wt = str(box.install / "b0-failed.exe")
    if case == "manual":
        (box.install / "b0-host.exe").unlink()
    write_json(box.install / "case.json", {"wt": wt, "project": str(box.project), "prompt": PROMPT})
    command = [str(box.install / "b0-job.exe")] if job else [
        sys.executable, "-I", "-S", str(box.install / "fixture.py"), "api",
    ]
    with (box.root / "api.log").open("wb") as log:
        parent = subprocess.Popen(command, cwd=box.project, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        try:
            outcome = poll_json(box.install / "outcome.json", 10)
            require(outcome is not None, "stand-in API did not report a launch outcome")
            if case in {"manual", "no-desktop"}:
                require(outcome["status"] == "manual", f"expected manual outcome: {outcome}")
                attempts = ["console"] if case == "manual" else []
                require(outcome["attempts"] == attempts, f"unexpected manual attempts: {outcome}")
                return check_manual(box, outcome)
            if case == "launcher-failed":
                return check_launcher_failure(box, outcome)
            return check_survival(box, case, job, outcome, parent)
        except RuntimeError as error:
            detail = (box.root / "api.log").read_bytes().decode(errors="replace").strip()
            raise RuntimeError(f"{error}\n{detail}" if detail else str(error)) from error
        finally:
            (box.install / "release").touch()
            if parent.poll() is None:
                parent.kill()
                parent.wait(timeout=5)
            opened = poll_json(box.install / "opened.json", 0.1)
            if opened:
                wait_for_exit(opened["entry_pid"], 5)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=[
        "helper", "wt", "console", "missing-wt", "launcher-failed", "manual", "no-desktop",
    ])
    parser.add_argument("--job", action="store_true", help="place the API fixture in a kill-on-close Job Object")
    args = parser.parse_args()
    if os.name != "nt" or platform.machine().lower() not in {"amd64", "x86_64"}:
        parser.exit(2, "Windows x64 is required for native B0 probes.\n")
    try:
        with tempfile.TemporaryDirectory(prefix="aiteam-b0-win-") as tmp:
            box = sandbox(Path(tmp))
            outcome = check_helper(box) if args.case == "helper" else check_console(box, args.case, args.job)
            print(json.dumps({"case": args.case, "platform": platform.platform(), **outcome}))
            if outcome["status"] in {"unavailable", "unknown"} or outcome.get("eligible_after_stop") is False:
                return 1
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"B0 probe failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

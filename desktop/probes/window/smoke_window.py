"""Build, sign, and exercise the hidden window on macOS arm64."""

import asyncio
import json
import os
import platform
import shutil
import socket
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

import uvicorn
from fixture import PageFixture
from starlette.responses import HTMLResponse

from aiteam.paths import API_HOST, api_url_for

SOURCE = Path(__file__).resolve().parent
EXPECTED = {
    "pages_loaded": 1,
    "writes": 1,
    "event_clients": 1,
    "events_sent": 1,
    "receipts": 1,
}


def build_and_sign(work: Path) -> Path:
    crate = work / "crate"
    crate.mkdir()
    for name in ("Cargo.toml", "Cargo.lock", "build.rs", "tauri.conf.json"):
        shutil.copy2(SOURCE / name, crate)
    for name in ("src", "icons"):
        shutil.copytree(SOURCE / name, crate / name)
    target = "aarch64-apple-darwin"
    artifact_dir = work / "target"
    subprocess.run(
        ["cargo", "build", "--locked", "--target", target, "--target-dir", str(artifact_dir)],
        cwd=crate,
        env={**os.environ, "CARGO_HOME": str(work / "cargo-home")},
        check=True,
    )
    executable = artifact_dir / target / "debug" / "b0-window-probe"
    architectures = subprocess.check_output(["lipo", "-archs", executable], text=True).split()
    if architectures != ["arm64"]:
        raise RuntimeError(f"unexpected executable architectures: {architectures}")
    print("executable-architecture arm64", flush=True)
    subprocess.run(["codesign", "--force", "--sign", "-", executable], check=True)
    subprocess.run(["codesign", "--verify", "--strict", "--verbose=2", executable], check=True)
    subprocess.run(["codesign", "--display", "--verbose=2", executable], check=True)
    return executable


@contextmanager
def loopback_listener():
    with socket.socket() as listener:
        listener.bind((API_HOST, 0))
        listener.listen()
        port = listener.getsockname()[1]
        yield listener, api_url_for(port)


async def run_window(executable: Path, work: Path, origin: str) -> tuple[int, list[str], bool]:
    home = work / "home"
    home.mkdir()
    temporary = work / "tmp"
    temporary.mkdir()
    process = await asyncio.create_subprocess_exec(
        executable, origin, work / "webview-data",
        cwd=work,
        env={"HOME": str(home), "CFFIXED_USER_HOME": str(home), "TMPDIR": str(temporary)},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    timed_out = False
    output_task = asyncio.create_task(process.communicate())
    try:
        await asyncio.wait_for(asyncio.shield(output_task), timeout=25)
    except TimeoutError:
        timed_out = True
    finally:
        if process.returncode is None:
            process.kill()
        stdout, _ = await output_task
    return process.returncode, stdout.decode(errors="replace").splitlines(), timed_out


async def exercise(executable: Path, work: Path) -> None:
    with loopback_listener() as (listener, origin), loopback_listener() as (outside, outside_origin):
        fixture = PageFixture(origin, outside_origin)
        outside_port = outside.getsockname()[1]
        outside_requests = 0

        async def app(scope, receive, send):
            nonlocal outside_requests
            if scope["server"][1] == outside_port:
                outside_requests += 1
                await HTMLResponse("<!doctype html><title>Unexpected navigation</title>")(scope, receive, send)
                return
            await fixture.app(scope, receive, send)

        server = uvicorn.Server(uvicorn.Config(
            app, lifespan="off", access_log=False, log_level="warning", timeout_graceful_shutdown=2,
        ))
        serving = asyncio.create_task(server.serve(sockets=[listener, outside]))
        try:
            code, output, timed_out = await run_window(executable, work, origin)
        finally:
            server.should_exit = True
            await serving

        observed = fixture.observations()
        print("\n".join(output))
        print(json.dumps({
            "origin": origin,
            "outside_origin": outside_origin,
            **observed,
            "outside_requests": outside_requests,
            "exit_code": code,
            "timed_out": timed_out,
        }), flush=True)
        required = {
            "window-hidden",
            f"navigation-denied {outside_origin}/escape",
            "window-close-requested",
        }
        if timed_out or code or outside_requests or observed != EXPECTED or required.difference(output):
            raise RuntimeError("hidden same-origin window probe failed")


def main() -> None:
    if (platform.system(), platform.machine()) != ("Darwin", "arm64"):
        raise SystemExit("This smoke command requires native macOS arm64.")
    with tempfile.TemporaryDirectory(prefix="b0-window-") as directory:
        work = Path(directory)
        executable = build_and_sign(work)
        asyncio.run(exercise(executable, work))


if __name__ == "__main__":
    main()

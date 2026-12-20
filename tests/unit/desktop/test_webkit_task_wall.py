import json
import select
import socket
import subprocess
import sys
from contextlib import contextmanager, suppress
from http import HTTPStatus
from queue import Empty, Queue
from threading import Thread

import pytest
from desktop_webkit_fixture import compile_probe, sandbox_environment
from websockets.exceptions import ConnectionClosed
from websockets.sync.server import serve

from aiteam.api.ws.protocol import WSAck

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS WebKit")

PAGE = """<!doctype html>
<meta charset="utf-8">
<main>
  <span data-slot="select-value">Desktop shared project</span>
  <div role="button" aria-label="prefix-cross-view-created"><strong>prefix-cross-view-created</strong></div>
  <button aria-expanded="false">Completed 10</button>
</main>
<script>
let restrictions = Promise.resolve();
document.addEventListener('DOMContentLoaded', () => restrictions.then(() => {
  const socket = new WebSocket(`ws://${location.host}/ws/events`);
  socket.addEventListener('open', () => socket.send(JSON.stringify({type: 'subscribe', channel: '*'})));
  socket.addEventListener('message', ({data}) => {
    // Like the Dashboard, a hidden page applies no pushed change.
    if (document.visibilityState !== 'visible' || data.startsWith('{')) return;
    const card = document.querySelector('[role="button"]');
    if (data === 'complete') {
      card.remove();
      document.querySelector('button').textContent = 'Completed 1 · last 7 days 1';
    } else {
      card.setAttribute('aria-label', data);
      card.firstElementChild.textContent = data;
    }
  });
}));
</script>
"""


@pytest.fixture
def isolated_env(tmp_path):
    return sandbox_environment(tmp_path)


@pytest.fixture(scope="module")
def compiled_probe(tmp_path_factory):
    directory = tmp_path_factory.mktemp("webkit-build")
    return compile_probe(directory)


@contextmanager
def loopback_server(requests, *, page=None, redirect=None, sockets=None):
    def on_request(connection, request):
        requests.put(request.path)
        if request.path == "/ws/events" and sockets is not None:
            return None
        if request.path != "/tasks":
            return connection.respond(HTTPStatus.NOT_FOUND, "Missing")
        if redirect is not None:
            response = connection.respond(HTTPStatus.FOUND, "Redirect")
            response.headers["Location"] = redirect
            return response
        response = connection.respond(HTTPStatus.OK, page)
        response.headers["Content-Type"] = "text/html; charset=utf-8"
        return response

    def on_socket(connection):
        sockets.put((connection.recv(timeout=15), connection))
        with suppress(ConnectionClosed):
            connection.recv()

    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        assert port != 8000
        with serve(on_socket, sock=listener, process_request=on_request) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield f"http://127.0.0.1:{port}"
            finally:
                server.shutdown()
                thread.join(timeout=5)


def assert_signal(process, expected):
    ready, _, _ = select.select([process.stdout], [], [], 15)
    assert ready, f"Timed out waiting for {expected}"
    output = process.stdout.readline()
    assert output, process.stderr.read()
    assert output.strip() == expected


def page_with_rejected_actions(outside):
    outside_ws = outside.replace("http:", "ws:", 1)
    return PAGE + f"""<script>
            restrictions = (async () => {{
                alert('Fixture alert');
                if (confirm('Fixture confirm') || prompt('Fixture prompt') !== null) throw Error();
                if (window.open('{outside}/opened') !== null) throw Error();
                await Promise.all([
                    fetch('{outside}/fetch').catch(() => {{}}),
                    new Promise(resolve => {{
                        const blockedSocket = new WebSocket('{outside_ws}/socket');
                        blockedSocket.addEventListener('error', resolve);
                        blockedSocket.addEventListener('open', resolve);
                    }}),
                    new Promise(resolve => {{
                        const blockedImage = new Image();
                        blockedImage.onerror = blockedImage.onload = resolve;
                        blockedImage.src = '{outside}/image';
                    }}),
                ]);
            }})();
        </script>"""


def test_observes_task_card_lifecycle_without_leaving_its_origin(compiled_probe, isolated_env):
    requests: Queue[str] = Queue()
    outside_requests: Queue[str] = Queue()
    sockets: Queue = Queue()
    with loopback_server(outside_requests) as outside:
        page = page_with_rejected_actions(outside)
        with loopback_server(requests, page=page, sockets=sockets) as origin:
            with subprocess.Popen(
                [compiled_probe, f"{origin}/tasks"],
                env=isolated_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ) as process:
                try:
                    try:
                        subscribe, events = sockets.get(timeout=15)
                    except Empty:
                        if process.poll() is not None:
                            pytest.fail(process.stderr.read())
                        pytest.fail("The task wall fixture never received its subscription")
                    assert json.loads(subscribe) == {"type": "subscribe", "channel": "*"}
                    for command, signal in (
                        (WSAck(action="subscribe", detail="*").model_dump_json(), "READY"),
                        ("cross-view-created", "CREATED"),
                        ("cross-view-renamed", "RENAMED"),
                        ("complete", "COMPLETED"),
                    ):
                        events.send(command)
                        assert_signal(process, signal)
                    output, diagnostics = process.communicate(timeout=5)
                    assert process.returncode == 0, diagnostics
                    assert output == ""
                finally:
                    if process.poll() is None:
                        process.kill()

    assert outside_requests.empty()
    assert list(requests.queue).count("/tasks") == 1


def test_blocks_navigation_redirect(compiled_probe, isolated_env):
    requests: Queue[str] = Queue()
    with loopback_server(requests, redirect="/other") as origin:
        result = subprocess.run(
            [compiled_probe, f"{origin}/tasks"], env=isolated_env,
            capture_output=True, text=True, timeout=15,
        )
    assert result.returncode != 0
    assert result.stdout == ""
    assert "navigation" in result.stderr
    assert list(requests.queue) == ["/tasks"]


@pytest.mark.parametrize(
    "args",
    [
        pytest.param([], id="missing"),
        pytest.param(["http://127.0.0.1:49152/tasks", "extra"], id="extra"),
        pytest.param(["http://127.0.0.1:8000/tasks"], id="reserved-port"),
        pytest.param(["http://127.0.0.1:49152/"], id="other-path"),
        pytest.param(["http://127.0.0.1:49152/tasks?x=1"], id="query"),
        pytest.param(["http://127.0.0.1:49152/tasks#x"], id="fragment"),
        pytest.param(["http://localhost:49152/tasks"], id="hostname"),
        pytest.param(["https://127.0.0.1:49152/tasks"], id="https"),
    ],
)
def test_rejects_arguments_before_starting_webkit(compiled_probe, isolated_env, args):
    result = subprocess.run(
        [compiled_probe, *args], env=isolated_env, capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == "Expected one URL for the isolated loopback task wall.\n"

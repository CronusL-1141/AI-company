from pathlib import Path
from runpy import run_path

from starlette.testclient import TestClient

PROBE = Path(__file__).resolve().parents[3] / "desktop" / "probes" / "window"


def test_window_write_and_event_round_trip():
    fixture = run_path(str(PROBE / "fixture.py"))
    origin = "http://127.0.0.1:49152"
    outside = "http://127.0.0.1:49153"
    app = fixture["PageFixture"](origin, outside).app

    with TestClient(app, base_url=origin) as page:
        home = page.get("/")
        assert home.status_code == 200
        assert outside in home.text

        with page.websocket_connect("/ws", headers={"origin": origin}) as events:
            response = page.post("/write", json={"value": "window-probe"}, headers={"origin": origin})
            assert response.status_code == 201
            message = events.receive_json()
            assert message["value"] == "window-probe"
            assert page.get("/complete", params={"receipt": "unrelated"}).status_code == 409
            assert page.get("/complete", params={"receipt": message["receipt"]}).status_code == 200
            assert page.get("/complete", params={"receipt": message["receipt"]}).status_code == 409

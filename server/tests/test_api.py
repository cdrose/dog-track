"""The full API's request checks (guard.py), parameter bounds and a few endpoint rules."""
import pytest
from fastapi.testclient import TestClient

from dogtrack.app import create_app
from dogtrack.guard import host_name
from dogtrack.public import PublicApp
from dogtrack.settings import Settings
from support import make_settings


@pytest.fixture()
def app(tmp_path):
    app = create_app(make_settings(tmp_path), start_mqtt=False)
    with TestClient(app):                                 # runs the lifespan (database)
        yield app


def test_host_names():
    assert host_name("127.0.0.1:8080") == "127.0.0.1"
    assert host_name("LocalHost") == "localhost"
    assert host_name("[::1]:8080") == "[::1]"
    assert Settings().allowed_hosts == ("127.0.0.1", "localhost", "[::1]")


def test_unknown_host_is_refused_on_the_full_api_but_not_on_the_lan_view(app):
    for base in ("http://127.0.0.1:8080", "http://localhost:8080", "http://[::1]:8080"):
        assert TestClient(app, base_url=base).get("/api/v1/health").status_code == 200, base
    evil = TestClient(app, base_url="http://rebound.example:8080")
    r = evil.get("/api/v1/nodes")
    assert r.status_code == 400 and "host" in r.json()["detail"].lower()
    assert evil.get("/docs").status_code == 400
    # the read-only view hands its requests to the same app; LAN clients use the server's own address
    lan = TestClient(PublicApp(app, None), base_url="http://192.168.1.10:8090")
    assert lan.get("/api/v1/nodes").status_code == 200


def test_allowed_hosts_from_the_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("DOGTRACK_ALLOWED_HOSTS", "dogs.example, 127.0.0.1")
    assert Settings.from_env().allowed_hosts == ("dogs.example", "127.0.0.1")
    app = create_app(Settings(db_path=str(tmp_path / "x.db"), allowed_hosts=("*",)), start_mqtt=False)
    with TestClient(app, base_url="http://anything.example") as c:
        assert c.get("/api/v1/health").status_code == 200


def test_changes_need_json_or_x_requested_with(app):
    c = TestClient(app)                                   # no X-Requested-With
    r = c.post("/api/v1/alerts/test")
    assert r.status_code == 403 and "X-Requested-With" in r.json()["detail"]
    assert c.delete("/api/v1/calibration").status_code == 403
    assert c.post("/api/v1/dogs/C0:FF:EE:00:00:01/check").status_code == 403
    # a "simple" cross-site request: text/plain body, or no content type at all
    assert c.put("/api/v1/alerts", content=b'{"topic": "x"}', headers={"Content-Type": "text/plain"}).status_code == 403
    assert c.put("/api/v1/alerts", content=b'{"topic": "x"}').status_code == 403
    assert c.get("/api/v1/alerts").json()["config"]["topic"] == ""
    # what the page sends
    assert c.put("/api/v1/alerts", json={"topic": "x"}).status_code == 200
    assert c.delete("/api/v1/calibration", headers={"X-Requested-With": "XMLHttpRequest"}).status_code == 200
    r = c.post("/api/v1/alerts/test", headers={"Content-Type": "application/json"})
    assert r.status_code == 502 and "network disabled" in r.json()["detail"]     # reached the handler


def test_query_and_body_bounds(client):
    for path, params in (("/api/v1/positions", {"hours": "nan"}), ("/api/v1/positions", {"hours": "inf"}),
                         ("/api/v1/positions", {"hours": 100_000}), ("/api/v1/positions", {"hours": 0}),
                         ("/api/v1/events", {"limit": 0}), ("/api/v1/events", {"limit": 10**6}),
                         ("/api/v1/ble/devices", {"limit": 10**6}), ("/api/v1/ble/devices", {"max_age_s": -1}),
                         ("/api/v1/sensors/AA:BB/readings", {"hours": "nan"}),
                         ("/api/v1/nodes/blegw-aa/devices", {"max_age_s": 0}),
                         ("/api/v1/sightings", {"addr": "AA", "seconds": 10**9})):
        assert client.get(path, params=params).status_code == 422, (path, params)
    assert client.get("/api/v1/positions", params={"hours": 744}).status_code == 200
    client.app.state.conn.execute("INSERT INTO nodes(id, state) VALUES ('blegw-aa', 'online')")
    r = client.patch("/api/v1/nodes/blegw-aa", content=b'{"x": NaN, "y": 0.5}',
                     headers={"Content-Type": "application/json"})
    assert r.status_code == 422
    r = client.patch("/api/v1/site", content=b'{"width_m": Infinity}', headers={"Content-Type": "application/json"})
    assert r.status_code == 422
    huge = "data:image/png;base64," + "A" * (12 * 1024 * 1024)
    assert client.put("/api/v1/site/image", json={"data_url": huge, "width": 1, "height": 1}).status_code == 422


def test_patch_site_changes_only_what_is_given(client):
    first = client.patch("/api/v1/site", json={"width_m": 40}).json()
    assert first["width_m"] == 40 and first["updated"]
    assert client.patch("/api/v1/site", json={}).json()["width_m"] == 40          # nothing given: kept
    conn = client.app.state.conn
    conn.execute("UPDATE site SET updated=1")
    r = client.patch("/api/v1/site", json={"width_m": 55.5}).json()
    assert r["width_m"] == 55.5 and r["updated"] > 1                              # bumped on a change
    assert client.patch("/api/v1/site", json={"width_m": None}).json()["width_m"] is None


def test_put_alerts_writes_nothing_when_it_refuses(client):
    r = client.put("/api/v1/alerts", json={"token": "tk_secret", "enabled": True})
    assert r.status_code == 422                                                   # no topic yet
    cfg = client.get("/api/v1/alerts").json()["config"]
    assert cfg["has_token"] is False and cfg["enabled"] is False


def test_collar_check_interval_minimum(client):
    r = client.put("/api/v1/collar-checks", json={"every_min": 9})
    assert r.status_code == 422 and "10 minutes" in r.json()["detail"]
    assert client.put("/api/v1/collar-checks", json={"every_min": 10}).status_code == 200


def test_revoke_unknown_node_is_404(client):
    assert client.delete("/api/v1/nodes/blegw-ffffff/access").status_code == 404

"""The read-only LAN view (public.py): only the page files and GET endpoints it reads get through."""
import base64
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dogtrack.app import create_app
from dogtrack.public import PublicApp
from support import API_HEADERS, make_settings

WEB = Path(__file__).resolve().parents[2] / "cockpit"
LAN = "http://192.168.1.10:8090"                         # how a phone on the LAN reaches the read-only view
PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


@pytest.fixture()
def clients(tmp_path):
    app = create_app(make_settings(tmp_path), start_mqtt=False)
    with TestClient(app, headers=API_HEADERS) as admin:  # runs the lifespan (database) on the main app
        yield admin, TestClient(PublicApp(app, WEB), base_url=LAN)


def test_page_and_stand_in_are_served_with_csp(clients):
    _, pub = clients
    r = pub.get("/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/dogtrack/index.html"
    r = pub.get("/dogtrack/index.html")
    assert r.status_code == 200 and "Dog Tracking" in r.text
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "dogtrackReadOnly: true" in pub.get("/base1/cockpit.js").text
    assert pub.get("/dogtrack/manifest.json").status_code == 404
    assert pub.get("/dogtrack/../dogtrack/index.html").status_code in (200, 404)   # no other files
    assert pub.get("/docs").status_code == 404


def test_reads_pass_writes_and_other_endpoints_do_not(clients):
    admin, pub = clients
    for path in ("/api/v1/health", "/api/v1/nodes", "/api/v1/site", "/api/v1/dogs",
                 "/api/v1/events", "/api/v1/positions"):
        assert pub.get(path).status_code == 200, path
    for path in ("/api/v1/sensors", "/api/v1/ble/devices", "/api/v1/ble/devices/C0:FF:EE:00:00:01",
                 "/api/v1/calibration", "/api/v1/alerts"):
        assert pub.get(path).status_code == 404, path          # the page doesn't show these
    url = "data:image/png;base64," + base64.b64encode(PNG_1PX).decode()
    r = pub.put("/api/v1/site/image", json={"data_url": url, "width": 1, "height": 1})
    assert r.status_code == 405 and r.headers["allow"] == "GET"
    assert pub.patch("/api/v1/site", json={"width_m": 10}).status_code == 405
    assert pub.patch("/api/v1/nodes/blegw-aa", json={"name": "x"}).status_code == 405
    assert pub.post("/api/v1/anything").status_code == 405
    assert pub.post("/api/v1/alerts/test").status_code == 405
    assert pub.post("/api/v1/dogs/C0:FF:EE:00:00:01/walk", json={"minutes": 60}).status_code == 405
    assert pub.put("/api/v1/dogs/C0:FF:EE:00:00:01", json={"name": "x"}).status_code == 405
    assert pub.get("/api/v1/node-config").status_code == 404
    assert pub.get("/api/v1/sightings").status_code == 404
    assert admin.get("/api/v1/site").json()["has_image"] == 0          # nothing changed
    # the main port still takes writes
    assert admin.put("/api/v1/site/image", json={"data_url": url, "width": 1, "height": 1}).status_code == 200
    assert pub.get("/api/v1/site/image").status_code == 200


def test_missing_page_files_still_serve_the_api(clients, tmp_path):
    admin, _ = clients
    pub = TestClient(PublicApp(admin.app, tmp_path / "nope"), base_url=LAN)
    assert pub.get("/").status_code == 503
    assert pub.get("/api/v1/health").status_code == 200

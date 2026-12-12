import base64
import time

import pytest

from dogtrack import positioning

from test_ingest import COLLAR_MAC, mk, send
from test_profiles import COLLAR

PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


def test_centroid_pulls_towards_the_stronger_node():
    pos = {"a": (0.0, 0.0), "b": (1.0, 0.0)}
    x, _ = positioning.centroid({"a": -60, "b": -60}, pos)
    assert x == pytest.approx(0.5)
    x, _ = positioning.centroid({"a": -60, "b": -80}, pos)
    assert 0 < x < 0.1                               # 20 dB stronger -> 1/d^2 weight ~40x
    x, y = positioning.centroid({"b": -90}, pos)     # one node -> at that node
    assert (x, y) == (1.0, 0.0)


def test_estimate_uses_only_placed_nodes_and_recent_sightings():
    conn, ing = mk()
    now = int(time.time() * 1000)
    for node in ("blegw-aa", "blegw-bb", "blegw-cc"):
        send(ing, node, "status", {"state": "online", "cfg": 42}, now=now)
    conn.execute("UPDATE nodes SET x=0.2, y=0.5 WHERE id='blegw-aa'")
    conn.execute("UPDATE nodes SET x=0.8, y=0.5 WHERE id='blegw-bb'")       # cc stays unplaced
    send(ing, "blegw-aa", "adv", {"seq": 1, "t0": now - 3000, "synced": True, "s": [
        {"a": COLLAR_MAC, "r": -60, "dt": 0, "t": "random", "h": "1", "p": COLLAR},
        {"a": COLLAR_MAC, "r": -62, "dt": 1600}]}, now=now)
    send(ing, "blegw-bb", "adv", {"seq": 1, "t0": now - 3000, "synced": True, "s": [
        {"a": COLLAR_MAC, "r": -66, "dt": 0, "t": "random", "h": "1", "p": COLLAR}]}, now=now)
    send(ing, "blegw-cc", "adv", {"seq": 1, "t0": now - 3000, "synced": True, "s": [
        {"a": COLLAR_MAC, "r": -40, "dt": 0, "t": "random", "h": "1", "p": COLLAR}]}, now=now)
    conn.execute("INSERT INTO sightings_raw(ts, node_id, addr, rssi) VALUES (?,?,?,?)",
                 (now - 60_000, "blegw-bb", COLLAR_MAC, -30))                # too old for the window
    assert positioning.estimate(conn, now) == 1
    p = conn.execute("SELECT * FROM positions").fetchone()
    assert p["nodes"] == 2 and p["best_node"] == "blegw-aa"
    assert 0.2 < p["x"] < 0.5 and p["y"] == pytest.approx(0.5)


def test_site_image_roundtrip_and_validation(client):
    assert client.get("/api/v1/site").json()["has_image"] == 0
    assert client.get("/api/v1/site/image").status_code == 404
    url = "data:image/png;base64," + base64.b64encode(PNG_1PX).decode()
    r = client.put("/api/v1/site/image", json={"data_url": url, "width": 1, "height": 1})
    assert r.status_code == 200 and r.json()["has_image"] == 1 and r.json()["image_type"] == "image/png"
    assert client.get("/api/v1/site/image").json()["data_url"] == url
    bad = "data:image/png;base64," + base64.b64encode(b"<svg onload=alert(1)>").decode()
    assert client.put("/api/v1/site/image", json={"data_url": bad, "width": 1, "height": 1}).status_code == 400
    assert client.patch("/api/v1/site", json={"width_m": 32.5}).json()["width_m"] == 32.5


def test_node_placement_dog_names_and_positions(client):
    conn = client.app.state.conn
    ing = client.app.state.ingest
    now = int(time.time() * 1000)
    send(ing, "blegw-aa", "status", {"state": "online", "cfg": 1}, now=now)
    assert client.patch("/api/v1/nodes/nope", json={"x": 0.1, "y": 0.1}).status_code == 404
    assert client.patch("/api/v1/nodes/blegw-aa", json={"x": 0.1}).status_code == 400
    assert client.patch("/api/v1/nodes/blegw-aa", json={"x": 1.5, "y": 0.1}).status_code == 422
    r = client.patch("/api/v1/nodes/blegw-aa", json={"name": "Deck", "x": 0.25, "y": 0.75}).json()
    assert r == {"id": "blegw-aa", "name": "Deck", "x": 0.25, "y": 0.75}

    send(ing, "blegw-aa", "adv", {"seq": 1, "t0": now - 2000, "synced": True, "s": [
        {"a": COLLAR_MAC, "r": -70, "dt": 0, "t": "random", "h": "1", "p": COLLAR}]}, now=now)
    positioning.estimate(conn, now)
    assert client.put(f"/api/v1/dogs/{COLLAR_MAC.lower()}", json={"name": "Rex"}).status_code == 200
    dogs = client.get("/api/v1/dogs").json()
    assert len(dogs) == 1
    d = dogs[0]
    assert d["label"] == "Rex" and d["tracker_id"] == "TESTTRK1" and d["sightings_60s"] == 1
    assert d["position"]["x"] == 0.25 and d["nodes"][0]["node_id"] == "blegw-aa"
    pos = client.get("/api/v1/positions", params={"hours": 1}).json()
    assert pos == {COLLAR_MAC: [[now, 0.25, 0.75]]}
    assert client.patch("/api/v1/nodes/blegw-aa", json={"clear_position": True}).json()["x"] is None

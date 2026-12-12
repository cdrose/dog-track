"""Calibration (calibration.py): recording fingerprints, the radio map, and its use by positioning."""
import math
import time

import pytest

from dogtrack import calibration, positioning

from test_ingest import COLLAR_MAC, send
from test_profiles import COLLAR

YARD_M = 30.0
GATEWAYS = {"blegw-aa": (0.1, 0.1), "blegw-bb": (0.9, 0.2), "blegw-cc": (0.5, 0.55)}
ASPECT = 10 / 16


def rssi_at(x, y, g):
    """Log-distance path loss with a wall between bb and the left half of the yard."""
    gx, gy = GATEWAYS[g]
    d = max(0.5, math.dist((x * YARD_M, y * ASPECT * YARD_M), (gx * YARD_M, gy * ASPECT * YARD_M)))
    r = -45 - 25 * math.log10(d)
    if g == "blegw-bb" and x < 0.5:
        r -= 8
    return round(r)


def fingerprint(x, y):
    return {g: float(rssi_at(x, y, g)) for g in GATEWAYS}


def err_m(a, b):
    return math.dist((a[0] * YARD_M, a[1] * ASPECT * YARD_M), (b[0] * YARD_M, b[1] * ASPECT * YARD_M))


def grid_points(n=4):
    return [((i + 0.5) / n, (j + 0.5) / n) for i in range(n) for j in range(n)]


def test_radio_map_interpolates_between_spots_and_beats_the_centroid():
    rm = calibration.RadioMap([(x, y, fingerprint(x, y)) for x, y in grid_points()], ASPECT)
    assert rm.gateways == sorted(GATEWAYS)
    worst_map = worst_centroid = 0.0
    for tx, ty in [(0.3, 0.3), (0.7, 0.4), (0.2, 0.8), (0.8, 0.8), (0.45, 0.6)]:      # between the spots
        obs = fingerprint(tx, ty)
        got = rm.locate(obs)
        worst_map = max(worst_map, err_m(got, (tx, ty)))
        cen = positioning.centroid(obs, GATEWAYS)
        worst_centroid = max(worst_centroid, err_m(cen, (tx, ty)))
    assert worst_map < 4.0                      # metres, in a 30 m yard
    assert worst_map < worst_centroid / 2


def test_radio_map_ignores_unusable_gateways_and_needs_one_heard():
    rm = calibration.RadioMap([(x, y, fingerprint(x, y)) for x, y in grid_points()], ASPECT)
    obs = fingerprint(0.25, 0.75)
    without_bb = rm.locate({g: v for g, v in obs.items() if g != "blegw-bb"}, usable={"blegw-aa", "blegw-cc"})
    assert err_m(without_bb, (0.25, 0.75)) < 6.0
    assert rm.locate({"blegw-zz": -60.0}) is None                  # no gateway the map knows
    assert rm.locate(obs, usable=set()) is None


def test_coverage_radius_follows_spacing():
    assert calibration.coverage_radius([(0.5, 0.3)]) == 0.08
    tight = calibration.coverage_radius([(0.1 * i, 0.0) for i in range(5)])
    assert tight == pytest.approx(0.15)
    assert calibration.coverage_radius([(0, 0), (1, 0)]) == 0.25


# ---- through the API and the positioner ----------------------------------------------------------

def hear(ing, x, y, t0, n=6, step=1500, only=None):
    """Every gateway hears the collar at (x, y) n times from t0."""
    for g in GATEWAYS:
        if only and g not in only:
            continue
        r = rssi_at(x, y, g)
        s = [{"a": COLLAR_MAC, "r": r + (k % 3 - 1), "dt": k * step} for k in range(n)]
        s[0].update({"t": "random", "h": "1", "p": COLLAR})
        send(ing, g, "adv", {"seq": t0 // 1000 % 100000, "t0": t0, "synced": True, "s": s}, now=t0 + n * step)


def setup_nodes(client, now):
    ing = client.app.state.ingest
    for g, (x, y) in GATEWAYS.items():
        send(ing, g, "status", {"state": "online", "cfg": 1}, now=now)
        client.app.state.conn.execute("UPDATE nodes SET x=?, y=? WHERE id=?", (x, y, g))
    return ing


def record(client, ing, x, y, t):
    """One calibration spot at server time t (the API's clock is patched)."""
    hear(ing, x, y, t - 20_000, n=2)                                 # heard recently, so the API accepts it
    r = client.post("/api/v1/calibration/points", json={"addr": COLLAR_MAC.lower(), "x": x, "y": y})
    assert r.status_code == 200, r.text
    p = r.json()
    assert p["status"] == "recording" and p["ends"] - p["started"] == calibration.RECORD_S * 1000
    hear(ing, x, y, p["started"] + 1000, n=12, step=2000)
    return p


def test_calibration_walk_end_to_end(client, monkeypatch):
    conn = client.app.state.conn
    clock = {"t": int(time.time() * 1000)}
    monkeypatch.setattr("dogtrack.api.now_ms", lambda: clock["t"])
    ing = setup_nodes(client, clock["t"])

    cal = client.get("/api/v1/calibration").json()
    assert cal["active"] is False and cal["points"] == [] and cal["recording"] is None

    # nothing heard from the collar yet -> refused; unknown collar -> 404
    hear(ing, 0.5, 0.5, clock["t"] - 120_000, n=1)
    r = client.post("/api/v1/calibration/points", json={"addr": COLLAR_MAC, "x": 0.5, "y": 0.5})
    assert r.status_code == 409 and "last minute" in r.json()["detail"]
    assert client.post("/api/v1/calibration/points", json={"addr": "AA:BB:CC:DD:EE:FF", "x": 0.5,
                                                           "y": 0.5}).status_code == 404

    spots = grid_points()
    for k, (x, y) in enumerate(spots):
        clock["t"] += 60_000
        p = record(client, ing, x, y, clock["t"])
        if k == 0:     # a second spot while the first is still recording
            r = client.post("/api/v1/calibration/points", json={"addr": COLLAR_MAC, "x": 0.9, "y": 0.9})
            assert r.status_code == 409 and "Still recording" in r.json()["detail"]
            assert client.get("/api/v1/calibration").json()["recording"]["id"] == p["id"]
        clock["t"] += (calibration.RECORD_S + 1) * 1000
        if k == calibration.MIN_POINTS - 2:
            calibration.finalize_due(conn, clock["t"])
            assert positioning.estimate(conn, clock["t"]) == 0 or \
                conn.execute("SELECT method FROM positions ORDER BY ts DESC").fetchone()["method"] == "centroid"

    cal = client.get("/api/v1/calibration").json()
    assert cal["active"] is True and cal["points_done"] == len(spots) and cal["recording"] is None
    first = cal["points"][0]
    assert first["status"] == "done" and set(first["rssi"]) == set(GATEWAYS) and first["rssi"]["blegw-aa"]["n"] >= 12
    assert cal["typical_error"] is not None and cal["typical_error_m"] is None       # no yard width yet
    assert cal["warnings"] == []
    client.patch("/api/v1/site", json={"width_m": YARD_M})
    cal = client.get("/api/v1/calibration").json()
    assert 0 < cal["typical_error_m"] < 8
    site = client.get("/api/v1/site").json()["calibration"]
    assert site["active"] is True and site["points_done"] == len(spots)

    # live positions now come from the radio map, and land near the true spot
    clock["t"] += 60_000
    hear(ing, 0.3, 0.35, clock["t"] - 9000, n=5, step=1500)
    assert positioning.estimate(conn, clock["t"]) == 1
    p = conn.execute("SELECT * FROM positions ORDER BY ts DESC LIMIT 1").fetchone()
    assert p["method"] == "calibration" and p["nodes"] == 3
    assert err_m((p["x"], p["y"]), (0.3, 0.35)) < 4.0

    # moving a gateway on the map, a new gateway and an offline one show up as warnings
    client.patch("/api/v1/nodes/blegw-bb", json={"x": 0.6, "y": 0.6})
    send(ing, "blegw-dd", "status", {"state": "online", "cfg": 1}, now=clock["t"])
    conn.execute("UPDATE nodes SET state='offline' WHERE id='blegw-cc'")
    kinds = {(w["kind"], w["node_id"]) for w in client.get("/api/v1/calibration").json()["warnings"]}
    assert kinds == {("moved", "blegw-bb"), ("new", "blegw-dd"), ("offline", "blegw-cc")}

    # a spot nobody heard fails; delete one spot; start over
    clock["t"] += 60_000
    hear(ing, 0.5, 0.5, clock["t"] - 10_000, n=1)
    r = client.post("/api/v1/calibration/points", json={"addr": COLLAR_MAC, "x": 0.99, "y": 0.99})
    clock["t"] += (calibration.RECORD_S + 1) * 1000
    pts = client.get("/api/v1/calibration").json()["points"]
    assert pts[-1]["id"] == r.json()["id"] and pts[-1]["status"] == "failed"
    assert client.delete(f"/api/v1/calibration/points/{pts[0]['id']}").json() == {"deleted": pts[0]["id"]}
    assert client.delete("/api/v1/calibration/points/99999").status_code == 404
    assert client.delete("/api/v1/calibration").json()["deleted"] == len(pts) - 1
    assert client.get("/api/v1/calibration").json()["active"] is False
    assert client.get("/api/v1/events").json()[0]["kind"] == "calibration_cleared"


def test_positions_table_gets_method_column_on_old_databases(tmp_path):
    import sqlite3
    from dogtrack import db
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE positions (ts INTEGER NOT NULL, addr TEXT NOT NULL, x REAL NOT NULL, y REAL NOT NULL, "
                "nodes INTEGER NOT NULL, best_node TEXT, best_rssi REAL, PRIMARY KEY (addr, ts))")
    old.commit()
    old.close()
    conn = db.connect(str(path))
    assert "method" in {r["name"] for r in conn.execute("PRAGMA table_info(positions)")}


def test_only_online_gateways_take_part_and_stale_ones_are_flagged():
    from dogtrack import db
    conn = db.connect(":memory:")
    for nid, state in (("blegw-aa", "online"), ("blegw-bb", "stale"), ("blegw-cc", "sleeping"),
                       ("blegw-dd", "offline"), ("blegw-ee", None)):
        conn.execute("INSERT INTO nodes(id, state) VALUES (?,?)", (nid, state))
    assert calibration.online_nodes(conn) == {"blegw-aa"}
    for k, (x, y) in enumerate(grid_points(2)):
        conn.execute("INSERT INTO calib_points(addr, x, y, started, ends, status, rssi, layout) "
                     "VALUES (?,?,?,?,?, 'done', ?, '{}')",
                     (COLLAR_MAC, x, y, k, k + 1, '{"blegw-aa": {"median": -60, "n": 5}, '
                                                  '"blegw-bb": {"median": -70, "n": 5}}'))
    kinds = {(w["kind"], w["node_id"]) for w in calibration.summary(conn, 10)["warnings"]}
    assert ("stale", "blegw-bb") in kinds


def test_map_cache_rebuilds_when_spots_change():
    from dogtrack import db
    conn = db.connect(":memory:")
    maps = calibration.MapCache()
    assert maps.radio_map(conn) is None
    for k, (x, y) in enumerate(grid_points(2)):
        conn.execute("INSERT INTO calib_points(addr, x, y, started, ends, status, rssi, layout) "
                     "VALUES (?,?,?,?,?, 'done', ?, '{}')",
                     (COLLAR_MAC, x, y, k, k + 1, '{"blegw-aa": {"median": -60, "n": 5}}'))
    first = maps.radio_map(conn)
    assert first is not None and maps.radio_map(conn) is first
    conn.execute("DELETE FROM calib_points WHERE id=1")
    assert maps.radio_map(conn) is None

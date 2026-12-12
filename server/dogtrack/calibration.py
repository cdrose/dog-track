"""Calibration: a radio map of the yard from fingerprints recorded at known spots.

Recording: the collar is put down at a spot, the spot is clicked on the yard map, and for RECORD_S the
server collects every advert the gateways hear from that collar. The fingerprint is each gateway's median
RSSI over that time (gateways with fewer than MIN_SAMPLES adverts count as not hearing it).

Radio map: the yard is a GRID_W-wide grid of cells. For every gateway in the fingerprints, the expected RSSI
in each cell is interpolated from the recorded spots (inverse-distance weighting; a spot where the gateway
heard nothing counts as FLOOR_DBM). Cells further than `radius` from every spot are left out, so the map
never claims more than the walk covered.

Locating: a live reading (median RSSI per gateway over the last positioning window) is compared with every
cell. The cost per gateway is the squared dB difference, capped at CAP_DB^2 so one odd gateway can't
dominate. Cells are weighted by exp(-cost / 2 SIGMA^2) and the estimate is the weighted mean of the best
TOP_CELLS. That interpolates between the spots, which is what lets a dozen spots cover the whole yard.

Only gateways that are online take part in the match. A gateway that isn't in the fingerprints (added after
the walk) is ignored. Moving a gateway invalidates the fingerprints: GET /calibration warns when one was
moved on the map since the walk, and "Start over" clears them."""
from __future__ import annotations

import json
import math
import sqlite3
from statistics import median

RECORD_S = 30
MIN_POINTS = 4                 # fewer than this: positions keep using the gateway centroid
MIN_SAMPLES = 2
FLOOR_DBM = -100.0
CAP_DB = 15.0
SIGMA_DB = 6.0
TOP_CELLS = 25
GRID_W = 64
DEFAULT_ASPECT = 10 / 16       # height / width when there's no yard picture (the page's 16:10 stage)
MOVED = 0.01                   # a gateway pin moved further than this (fraction of width) since the walk


def aspect(conn: sqlite3.Connection) -> float:
    r = conn.execute("SELECT width, height FROM site WHERE id=1").fetchone()
    return (r["height"] / r["width"]) if r and r["width"] and r["height"] else DEFAULT_ASPECT


# ---- recording -----------------------------------------------------------------------------------

def start(conn: sqlite3.Connection, addr: str, x: float, y: float, now: int, seconds: int = RECORD_S) -> dict:
    layout = {r["id"]: [r["x"], r["y"]] for r in conn.execute(
        "SELECT id, x, y FROM nodes WHERE x IS NOT NULL AND y IS NOT NULL")}
    cur = conn.execute("INSERT INTO calib_points(addr, x, y, started, ends, status, layout) "
                       "VALUES (?,?,?,?,?, 'recording', ?)",
                       (addr, round(x, 4), round(y, 4), now, now + seconds * 1000, json.dumps(layout)))
    return point(conn, cur.lastrowid)


def recording(conn: sqlite3.Connection) -> dict | None:
    r = conn.execute("SELECT id FROM calib_points WHERE status='recording' ORDER BY id LIMIT 1").fetchone()
    return point(conn, r["id"]) if r else None


def finalize_due(conn: sqlite3.Connection, now: int) -> int:
    """Turn every recording whose time is up into a fingerprint (or a failure). Returns how many."""
    due = conn.execute("SELECT id, addr, started, ends FROM calib_points WHERE status='recording' AND ends <= ?",
                       (now,)).fetchall()
    for p in due:
        by_node: dict[str, list[int]] = {}
        for r in conn.execute("SELECT node_id, rssi FROM sightings_raw WHERE addr=? AND ts > ? AND ts <= ?",
                              (p["addr"], p["started"], p["ends"])):
            by_node.setdefault(r["node_id"], []).append(r["rssi"])
        fp = {nid: {"median": float(median(v)), "n": len(v)} for nid, v in by_node.items() if len(v) >= MIN_SAMPLES}
        if fp:
            conn.execute("UPDATE calib_points SET status='done', rssi=? WHERE id=?", (json.dumps(fp), p["id"]))
        else:
            conn.execute("UPDATE calib_points SET status='failed', rssi=? WHERE id=?",
                         (json.dumps({nid: {"median": float(median(v)), "n": len(v)} for nid, v in by_node.items()}),
                          p["id"]))
    return len(due)


def point(conn: sqlite3.Connection, pid: int) -> dict | None:
    r = conn.execute("SELECT * FROM calib_points WHERE id=?", (pid,)).fetchone()
    return _row(r) if r else None


def _row(r) -> dict:
    d = dict(r)
    d["rssi"] = json.loads(d["rssi"]) if d.get("rssi") else {}
    d["layout"] = json.loads(d["layout"]) if d.get("layout") else {}
    return d


def points(conn: sqlite3.Connection) -> list[dict]:
    return [_row(r) for r in conn.execute("SELECT * FROM calib_points ORDER BY id")]


# ---- radio map -----------------------------------------------------------------------------------

class RadioMap:
    def __init__(self, pts: list[tuple[float, float, dict[str, float]]], asp: float):
        """pts: (x, y, {gateway: median RSSI}) per recorded spot; x, y are fractions of the yard picture."""
        self.gateways = sorted({g for _, _, fp in pts for g in fp})
        xy = [(x, y * asp) for x, y, _ in pts]           # distances in units of the picture's width
        self.radius = coverage_radius(xy)
        gw, gh = GRID_W, max(1, round(GRID_W * asp))
        self.cells: list[tuple[float, float]] = []       # (x, y) fractions
        self.expect: list[list[float]] = []              # per cell, expected RSSI per gateway
        r2 = self.radius ** 2
        for j in range(gh):
            for i in range(gw):
                cx, cy = (i + 0.5) / gw, (j + 0.5) / gh
                d2 = [(cx - px) ** 2 + (cy * asp - py) ** 2 for px, py in xy]
                if min(d2) > r2:
                    continue
                w = [1.0 / (d + 1e-4) for d in d2]
                tw = sum(w)
                self.cells.append((cx, cy))
                self.expect.append([sum(wk * fp.get(g, FLOOR_DBM) for wk, (_, _, fp) in zip(w, pts)) / tw
                                    for g in self.gateways])

    def locate(self, obs: dict[str, float], usable: set[str] | None = None) -> tuple[float, float] | None:
        """Best guess for a reading {gateway: RSSI}; None if none of the map's (usable) gateways heard it."""
        idx = [k for k, g in enumerate(self.gateways) if usable is None or g in usable]
        if not self.cells or not any(self.gateways[k] in obs for k in idx):
            return None
        o = [obs.get(self.gateways[k], FLOOR_DBM) for k in idx]
        cap2 = CAP_DB ** 2
        scored = []
        for c, exp in zip(self.cells, self.expect):
            cost = sum(min((ov - exp[k]) ** 2, cap2) for ov, k in zip(o, idx)) / len(idx)
            scored.append((cost, c))
        scored.sort(key=lambda t: t[0])
        best = scored[:TOP_CELLS]
        c0 = best[0][0]
        ws = [math.exp(-(cost - c0) / (2 * SIGMA_DB ** 2)) for cost, _ in best]
        tw = sum(ws)
        return (sum(w * c[0] for w, (_, c) in zip(ws, best)) / tw,
                sum(w * c[1] for w, (_, c) in zip(ws, best)) / tw)


def coverage_radius(xy: list[tuple[float, float]]) -> float:
    """How far from a recorded spot the map is trusted (fraction of the picture's width)."""
    if len(xy) < 2:
        return 0.08
    nn = [min(math.dist(a, b) for b in xy if b is not a) for a in xy]
    return min(0.25, max(0.08, 1.5 * median(nn)))


def _usable_points(conn) -> list[tuple[float, float, dict[str, float]]]:
    return [(p["x"], p["y"], {g: v["median"] for g, v in p["rssi"].items()})
            for p in points(conn) if p["status"] == "done"]


def _key(conn: sqlite3.Connection) -> tuple:
    sig = conn.execute("SELECT count(*), coalesce(max(id), 0), coalesce(sum(length(rssi)), 0), "
                       "coalesce(sum(x + y), 0) FROM calib_points WHERE status='done'").fetchone()
    return (tuple(sig), round(aspect(conn), 4))


class MapCache:
    """The radio map and the leave-one-out check, rebuilt only when the fingerprints or the picture's shape
    change. One per database (the app keeps one in its state); a new one computes everything afresh."""

    def __init__(self):
        self._map_key: tuple | None = None
        self._map: RadioMap | None = None
        self._loo_key: tuple | None = None
        self._loo: dict[int, float] = {}

    def radio_map(self, conn: sqlite3.Connection) -> RadioMap | None:
        """The current radio map, or None while there are fewer than MIN_POINTS fingerprints."""
        key = _key(conn)
        if key != self._map_key:
            pts = _usable_points(conn)
            self._map_key, self._map = key, (RadioMap(pts, key[1]) if len(pts) >= MIN_POINTS else None)
        return self._map

    def loo_errors(self, conn: sqlite3.Connection) -> dict[int, float]:
        """Leave-one-out check: locate each spot with a map built from all the others. {point id: error as a
        fraction of the picture's width}. Only with more than MIN_POINTS spots."""
        key = _key(conn)
        if key != self._loo_key:
            asp = key[1]
            done = [p for p in points(conn) if p["status"] == "done"]
            usable = [(p["x"], p["y"], {g: v["median"] for g, v in p["rssi"].items()}) for p in done]
            errors = {}
            if len(done) > MIN_POINTS:
                for k, p in enumerate(done):
                    got = RadioMap(usable[:k] + usable[k + 1:], asp).locate(usable[k][2])
                    if got:
                        errors[p["id"]] = math.dist((got[0], got[1] * asp), (p["x"], p["y"] * asp))
            self._loo_key, self._loo = key, errors
        return self._loo


def online_nodes(conn: sqlite3.Connection) -> set[str]:
    """Gateways whose readings count: only those reporting now (not offline, stale or asleep)."""
    return {r["id"] for r in conn.execute("SELECT id FROM nodes WHERE state='online'")}


# ---- summary for the UI --------------------------------------------------------------------------

def summary(conn: sqlite3.Connection, now: int, with_points: bool = True, maps: MapCache | None = None) -> dict:
    finalize_due(conn, now)
    pts = points(conn)
    done = [p for p in pts if p["status"] == "done"]
    asp = aspect(conn)
    width_m = (conn.execute("SELECT width_m FROM site WHERE id=1").fetchone() or {"width_m": None})["width_m"]
    usable = [(p["x"], p["y"]) for p in done]
    errors = (maps or MapCache()).loo_errors(conn)
    typical = median(errors.values()) if errors else None

    warnings = []
    current = {r["id"]: (r["x"], r["y"], r["state"]) for r in conn.execute("SELECT id, x, y, state FROM nodes")}
    in_map = sorted({g for p in done for g in p["rssi"]})
    if done:
        layout = done[-1]["layout"]
        for g in in_map:
            cur, then = current.get(g), layout.get(g)
            if cur and then and cur[0] is not None and math.dist((cur[0], cur[1] * asp), (then[0], then[1] * asp)) > MOVED:
                warnings.append({"kind": "moved", "node_id": g,
                                 "text": "was moved on the map after the calibration walk. If it was really moved, start over."})
            if cur and cur[2] == "offline":
                warnings.append({"kind": "offline", "node_id": g,
                                 "text": "is offline, so positions use the other gateways only."})
            elif cur and cur[2] == "stale":
                warnings.append({"kind": "stale", "node_id": g,
                                 "text": "has gone quiet, so positions use the other gateways only."})
            elif cur and cur[2] == "sleeping":
                warnings.append({"kind": "sleeping", "node_id": g,
                                 "text": "is asleep (night or low-battery mode), so positions use the other gateways only."})
        for g, cur in current.items():
            if g not in in_map and cur[2] != "offline":
                warnings.append({"kind": "new", "node_id": g,
                                 "text": "isn't part of the calibration yet. Add a few spots near it, or start over."})

    out = {
        "active": len(done) >= MIN_POINTS,
        "min_points": MIN_POINTS,
        "record_s": RECORD_S,
        "points_done": len(done),
        "typical_error": typical,                                  # fraction of the picture's width
        "typical_error_m": typical * width_m if (typical is not None and width_m) else None,
        "coverage_radius": coverage_radius([(x, y * asp) for x, y in usable]) if usable else None,
        "aspect": asp,
        "gateways": in_map,
        "warnings": warnings,
        "recording": recording(conn),
        "now": now,
    }
    if with_points:
        for p in pts:
            p["error"] = errors.get(p["id"])
            p["error_m"] = errors[p["id"]] * width_m if (p["id"] in errors and width_m) else None
            p.pop("layout", None)
        out["points"] = pts
    return out

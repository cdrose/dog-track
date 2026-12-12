"""Position estimates for positioning devices (collars), every ESTIMATE_EVERY_S.

For each collar, take the median RSSI per *placed* node over the last WINDOW_MS, and put the estimate
at the centroid of those nodes weighted by 1/d^2, where d comes from the log-distance path-loss model
d = 10^((P1m - RSSI) / (10 n)). P1m cancels out in the normalisation, so only n matters.
Coordinates are fractions of the yard image (x right, y down, 0..1).

What this can and can't do: the estimate always lies inside the convex hull of the nodes that heard
the collar. One node -> at that node; two nodes -> somewhere on the line between them. A useful 2-D
picture needs three or more nodes around the area, or a calibration walk: once there are enough
fingerprints, calibration.py's radio map takes over and this centroid is only the fallback."""
from __future__ import annotations

import sqlite3
from collections import defaultdict
from statistics import median

from . import calibration

WINDOW_MS = 10_000
ESTIMATE_EVERY_S = 10
PATH_LOSS_N = 2.5


def weight(rssi: float, n: float = PATH_LOSS_N) -> float:
    """1/d^2 up to a constant factor: 10^(2 * RSSI / (10 n))."""
    return 10 ** (rssi / (5 * n))


def centroid(rssi_by_node: dict[str, float], pos: dict[str, tuple[float, float]]) -> tuple[float, float]:
    ws = {nid: weight(r) for nid, r in rssi_by_node.items()}
    total = sum(ws.values())
    x = sum(pos[nid][0] * w for nid, w in ws.items()) / total
    y = sum(pos[nid][1] * w for nid, w in ws.items()) / total
    return x, y


def estimate(conn: sqlite3.Connection, now: int, maps: calibration.MapCache | None = None) -> int:
    """Write one positions row per collar heard in the last WINDOW_MS. With a calibration (MIN_POINTS or
    more fingerprints) the estimate comes from the radio map; otherwise, or when no calibrated gateway
    heard the collar, from the centroid of the placed nodes. `maps` keeps the radio map between calls.
    Returns rows written."""
    calibration.finalize_due(conn, now)
    radio = (maps or calibration.MapCache()).radio_map(conn)
    online = calibration.online_nodes(conn) if radio else set()
    placed = {r["id"]: (r["x"], r["y"], r["rssi_offset_db"] or 0.0) for r in conn.execute(
        "SELECT id, x, y, rssi_offset_db FROM nodes WHERE x IS NOT NULL AND y IS NOT NULL")}
    if not placed and not radio:
        return 0
    heard: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
    for r in conn.execute("SELECT addr, node_id, rssi FROM sightings_raw WHERE ts > ? AND ts <= ?",
                          (now - WINDOW_MS, now)):
        heard[r["addr"]][r["node_id"]].append(r["rssi"])
    pos = {nid: (p[0], p[1]) for nid, p in placed.items()}
    written = 0
    for addr, by_node in heard.items():
        raw = {nid: float(median(v)) for nid, v in by_node.items()}
        got = radio.locate(raw, online) if radio else None
        if got:
            x, y = got
            rssi, method = {nid: r for nid, r in raw.items() if nid in radio.gateways}, "calibration"
        else:
            rssi = {nid: r + placed[nid][2] for nid, r in raw.items() if nid in placed}
            if not rssi:
                continue
            x, y = centroid(rssi, pos)
            method = "centroid"
        best = max(rssi, key=rssi.get)
        conn.execute("INSERT OR REPLACE INTO positions(ts, addr, x, y, nodes, best_node, best_rssi, method) "
                     "VALUES (?,?,?,?,?,?,?,?)",
                     (now, addr, round(x, 4), round(y, 4), len(rssi), best, rssi[best], method))
        written += 1
    return written

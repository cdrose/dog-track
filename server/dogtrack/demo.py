"""Demo mode (DOGTRACK_DEMO=1): a made-up yard with three gateways and three dogs, so the whole system can be
tried without any hardware or MQTT broker.

A simulator plays the gateways' MQTT messages (status, telemetry, advert batches, census) straight into the
normal ingest queue, so positions, presence, alerts and the page work exactly as they do for real nodes.
The dogs wander the dog area on a random walk; now and then one of them slips out through the gate for a
few minutes, which raises a real "may have left the yard" alert (recorded, never pushed: the notifier runs
dry in demo mode). On first start the database is also given a day of history: a yard image, gateway
placement and names, collar checks, and past events.

Everything here is invented: the yard (docs/images/demo-yard.svg), the names and the addresses."""
from __future__ import annotations

import asyncio
import base64
import json
import math
import random
import secrets
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import calibration, positioning, presence
from .ble.profiles import TRACTIVE_UUID
from .util import now_ms

YARD_PNG = Path(__file__).with_name("demo_yard.png")
YARD_PX = (2400, 1500)
YARD_WIDTH_M = 60.0                       # the image is 800 x 500 drawing units, 60 m x 37.5 m
ASPECT = YARD_PX[1] / YARD_PX[0]

# The fenced dog area, as fractions of the image (x right, y down).
DOG_AREA = [(0.1375, 0.524), (0.1375, 0.144), (0.375, 0.104), (0.65, 0.116), (0.755, 0.196),
            (0.79, 0.392), (0.755, 0.524)]
GATE = (0.69, 0.53)
# Out through the gate, past the vege garden and away along the road.
ESCAPE_ROUTE = [GATE, (0.80, 0.62), (0.88, 0.80), (1.10, 0.95), (1.40, 0.98)]


@dataclass
class Gateway:
    id: str
    name: str
    x: float
    y: float
    ip: str
    solar: bool = False
    seq: int = 0
    heard: dict = field(default_factory=dict)        # addr -> rssi list for the census window


@dataclass
class Dog:
    addr: str
    name: str
    tracker: str
    x: float
    y: float
    speed: float = 0.0                               # m/s
    target: tuple[float, float] | None = None
    rest_until: float = 0.0
    route: list[tuple[float, float]] = field(default_factory=list)
    away_until: float = 0.0


GATEWAYS = [
    Gateway("blegw-a1b2c3", "Kitchen", 0.36, 0.55, "192.0.2.21"),
    Gateway("blegw-d4e5f6", "Garage", 0.15, 0.64, "192.0.2.22"),
    Gateway("blegw-0c1d2e", "Garden Shed", 0.695, 0.29, "192.0.2.23", solar=True),
]
DOGS = [
    Dog("C0:FF:EE:00:00:01", "Biscuit", "TDEMOBSC", 0.30, 0.40),
    Dog("C0:FF:EE:00:00:02", "Pepper", "TDEMOPPR", 0.55, 0.30),
    Dog("C0:FF:EE:00:00:03", "Juno", "TDEMOJNO", 0.45, 0.45),
]
# Other Bluetooth devices around (phones, a TV, a neighbour's car): they only show up in the census.
BACKGROUND = [(f"5A:{i:02X}:3C:7E:91:{(i * 37) % 256:02X}", x, y) for i, (x, y) in
              enumerate([(0.30, 0.70), (0.25, 0.68), (0.95, 0.97), (0.50, 0.98), (0.40, 0.66), (0.20, 0.97)])]

TX_1M = -55.0                    # collar RSSI at 1 m
PATH_LOSS_N = 2.6
NOISE_DB = 4.0
FLOOR_DBM = -96
BATCH_S = 2.0
TELEMETRY_S = 30.0
CENSUS_S = 15.0
ESCAPE_EVERY_S = (25 * 60, 45 * 60)


def collar_payload(tracker: str) -> str:
    """Flags, the Tractive 128-bit service UUID and the tracker id as the name: 31 bytes, like the real one."""
    uuid = bytes.fromhex(TRACTIVE_UUID.replace("-", ""))[::-1]
    name = tracker.encode()
    return (bytes([2, 1, 6, 17, 7]) + uuid + bytes([len(name) + 1, 9]) + name).hex()


def inside(x: float, y: float, poly=DOG_AREA) -> bool:
    hit = False
    for (x1, y1), (x2, y2) in zip(poly, poly[1:] + poly[:1]):
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            hit = not hit
    return hit


def distance_m(ax: float, ay: float, bx: float, by: float) -> float:
    return math.hypot((ax - bx) * YARD_WIDTH_M, (ay - by) * YARD_WIDTH_M * ASPECT)


def rssi_at(gw: Gateway, x: float, y: float, rng: random.Random) -> int | None:
    d = max(distance_m(gw.x, gw.y, x, y), 1.0)
    r = TX_1M - 10 * PATH_LOSS_N * math.log10(d) + rng.gauss(0, NOISE_DB)
    return int(round(r)) if r >= FLOOR_DBM else None


class Simulator:
    def __init__(self, queue: asyncio.Queue, now_ms, seed: int | None = None):
        self.queue, self.now_ms = queue, now_ms
        self.rng = random.Random(seed)
        self.dogs = [Dog(**{k: getattr(d, k) for k in ("addr", "name", "tracker", "x", "y")}) for d in DOGS]
        self.gateways = [Gateway(**{k: getattr(g, k) for k in ("id", "name", "x", "y", "ip", "solar")})
                         for g in GATEWAYS]
        self.payloads = {d.addr: collar_payload(d.tracker) for d in self.dogs}
        self.next_escape = self.rng.uniform(8 * 60, 15 * 60)

    def _put(self, gw: Gateway, kind: str, body: dict, retained: bool = False) -> None:
        msg = (f"blegw/v1/{gw.id}/{kind}", json.dumps(body).encode(), retained, self.now_ms())
        try:
            self.queue.put_nowait(msg)
        except asyncio.QueueFull:
            pass

    # ---- dogs --------------------------------------------------------------------------------------

    def _new_target(self) -> tuple[float, float]:
        while True:
            x, y = self.rng.uniform(0.15, 0.78), self.rng.uniform(0.12, 0.51)
            if inside(x, y):
                return x, y

    def move(self, t: float, dt: float) -> None:
        if t >= self.next_escape and not any(d.route for d in self.dogs):
            dog = self.rng.choice(self.dogs)
            dog.route, dog.target, dog.speed = list(ESCAPE_ROUTE), None, 1.3
            self.next_escape = t + self.rng.uniform(*ESCAPE_EVERY_S)
        for d in self.dogs:
            if d.away_until:                               # off down the road: wait, then come back home
                if t < d.away_until:
                    continue
                d.away_until, d.route, d.speed = 0.0, list(reversed(ESCAPE_ROUTE)) + [self._new_target()], 1.2
            if t < d.rest_until:
                continue
            if d.target is None:
                if d.route:
                    d.target = d.route.pop(0)
                else:
                    d.target, d.speed = self._new_target(), self.rng.uniform(0.3, 1.4)
            tx, ty = d.target
            gap = distance_m(d.x, d.y, tx, ty)
            step = d.speed * dt
            if gap <= step:
                d.x, d.y, d.target = tx, ty, None
                if d.route:
                    continue
                if d.x > 1.0:                              # reached the end of the escape route
                    d.away_until = t + self.rng.uniform(6 * 60, 10 * 60)
                else:
                    d.rest_until = t + self.rng.uniform(5, 90)
            else:
                f = step / gap
                d.x += (tx - d.x) * f
                d.y += (ty - d.y) * f

    # ---- gateways ----------------------------------------------------------------------------------

    def boot(self) -> None:
        for gw in self.gateways:
            self._put(gw, "status", {"state": "online", "fw": "0.6.2", "ip": gw.ip, "boot": "poweron",
                                     "name": gw.id}, retained=True)

    def batch(self) -> None:
        now = self.now_ms()
        for gw in self.gateways:
            samples = []
            for d in self.dogs:
                for k in range(2):                          # a collar advertises about once a second
                    if self.rng.random() > 0.75:            # ... and the scan catches most of them
                        continue
                    r = rssi_at(gw, d.x, d.y, self.rng)
                    if r is None:
                        continue
                    samples.append({"a": d.addr, "t": "random", "r": r, "dt": int(k * 1000 + self.rng.random() * 900),
                                    "p": self.payloads[d.addr]})
                    gw.heard.setdefault(d.addr, []).append(r)
            gw.seq += 1
            self._put(gw, "adv", {"seq": gw.seq, "t0": now - int(BATCH_S * 1000), "synced": True, "s": samples})

    def census(self) -> None:
        now = self.now_ms()
        for gw in self.gateways:
            entries = []
            for addr, rs in gw.heard.items():
                entries.append({"a": addr, "t": "random", "r": int(sum(rs) / len(rs)), "rmin": min(rs),
                                "rmax": max(rs), "n": len(rs), "age": 0, "trk": True})
            for addr, x, y in BACKGROUND:
                r = rssi_at(gw, x, y, self.rng)
                if r is not None:
                    entries.append({"a": addr, "t": "random", "r": r, "rmin": r - 3, "rmax": r + 3,
                                    "n": self.rng.randint(5, 40), "age": self.rng.randint(0, 3000)})
            gw.heard.clear()
            self._put(gw, "census", {"t": now, "window_s": int(CENSUS_S), "d": entries})

    def telemetry(self, uptime_s: int) -> None:
        for i, gw in enumerate(self.gateways):
            body = {"t": self.now_ms(), "uptime_s": uptime_s + 86_400 * (i + 1), "heap": 44_000 - 900 * i,
                    "heap_min": 17_500, "wifi_rssi": -58 - 9 * i, "wifi_drops": 0, "adv_per_s": 14 + i,
                    "devices": 40 + 7 * i, "track_rules": 2, "track_dropped": 0, "publish_failed": 0,
                    "mqtt_connects": 1, "scan": {"interval_ms": 50, "window_ms": 30}, "fw": "0.6.2"}
            if gw.solar:
                body["power"] = {"mode": "full", "hold": "", "sleep": True, "batt_v": 4.19, "panel_v": 6.7,
                                 "wakes": 96, "slept_s": 38_400, "stay_awake_s": 0}
            self._put(gw, "telemetry", body)


async def run(app) -> None:
    """The demo's background task: seed the database once, then play the gateways for ever."""
    st = app.state
    seed_database(st.conn, st.ingest.flush, presence_now=st.watch)
    sim = Simulator(st.queue, now_ms)
    sim.boot()
    t = since_telemetry = since_census = 0.0
    while True:
        await asyncio.sleep(BATCH_S)
        t += BATCH_S
        sim.move(t, BATCH_S)
        sim.batch()
        since_census += BATCH_S
        since_telemetry += BATCH_S
        if since_census >= CENSUS_S:
            sim.census()
            since_census = 0.0
        if since_telemetry >= TELEMETRY_S or t <= BATCH_S:
            sim.telemetry(int(t))
            since_telemetry = 0.0


# ---- one day of history ----------------------------------------------------------------------------

def seed_database(conn: sqlite3.Connection, flush=None, presence_now=None) -> bool:
    """Fill an empty database with the demo yard and a day of history. Returns False if it already has data."""
    if conn.execute("SELECT 1 FROM dogs LIMIT 1").fetchone():
        return False
    now = now_ms()
    rng = random.Random(7)
    if YARD_PNG.exists():
        conn.execute("INSERT OR REPLACE INTO site(id, image, image_type, width, height, width_m, updated) "
                     "VALUES (1,?,?,?,?,?,?)", (YARD_PNG.read_bytes(), "image/png", *YARD_PX, YARD_WIDTH_M, now))
    for gw in GATEWAYS:
        conn.execute("INSERT OR REPLACE INTO nodes(id, name, ip, fw, state, boot, first_seen, last_seen, "
                     "state_since, x, y) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (gw.id, gw.name, gw.ip, "0.6.2", "offline", "poweron", now - 30 * 86_400_000,
                      now - 60_000, now - 60_000, gw.x, gw.y))
        conn.execute("INSERT OR REPLACE INTO node_secrets(node_id, api_token, adopted_at, host) VALUES (?,?,?,?)",
                     (gw.id, secrets.token_urlsafe(24), now - 30 * 86_400_000, gw.ip))
    for i, d in enumerate(DOGS):
        attrs = {"battery_pct": [82, 64, 47][i], "battery_at": now - (35 + 9 * i) * 60_000, "fw_rev": "6.4.1",
                 "check": {"at": now - (35 + 9 * i) * 60_000, "ok": True, "reason": "done",
                           "node_id": GATEWAYS[i % 3].id, "ms": 2900 + 350 * i}}
        conn.execute("INSERT OR REPLACE INTO ble_devices(addr, addr_type, name, profile, first_seen, last_seen, "
                     "payload, decoded, attributes) VALUES (?,?,?,?,?,?,?,?,?)",
                     (d.addr, "random", d.tracker, "tractive_dog6", now - 30 * 86_400_000, now - 60_000,
                      collar_payload(d.tracker), json.dumps({"tracker_id": d.tracker}), json.dumps(attrs)))
        conn.execute("INSERT OR REPLACE INTO dogs(addr, name) VALUES (?,?)", (d.addr, d.name))
        conn.execute("INSERT OR REPLACE INTO dog_presence(addr, state, since, reminders) VALUES (?,?,?,0)",
                     (d.addr, "home", now - 3 * 3_600_000))
        for h in range(1, 13):                               # hourly collar checks
            at = now - (35 + 9 * i) * 60_000 - (h - 1) * 3_600_000
            ok = not (h == 5 and i == 2)
            conn.execute("INSERT INTO gatt_jobs(id, addr, node_id, kind, requested, ended, status, reason, result) "
                         "VALUES (?,?,?,?,?,?,?,?,?)",
                         (f"demo-{i}-{h}", d.addr, GATEWAYS[(i + h) % 3].id, "scheduled", at, at + 3000,
                          "done" if ok else "failed", "done" if ok else "timeout",
                          json.dumps({"ok": ok, "duration_ms": 2800 + rng.randint(0, 900),
                                      "results": [{"op": "read", "chr": "2a19", "ok": True,
                                                   "value": f"{attrs['battery_pct'] + (h - 1) // 4:02x}"}]
                                      if ok else []})))

    def ev(ago_min: float, kind: str, severity: str = "info", node: str | None = None, addr: str | None = None,
           payload: dict | None = None) -> None:
        conn.execute("INSERT INTO events(ts, kind, severity, node_id, addr, payload) VALUES (?,?,?,?,?,?)",
                     (now - int(ago_min * 60_000), kind, severity, node, addr,
                      json.dumps(payload) if payload is not None else None))

    def clock(ago_min: float) -> str:
        return time.strftime("%H:%M", time.localtime((now - ago_min * 60_000) / 1000))

    solar = GATEWAYS[2].id
    ev(14 * 60, "power_mode", node=solar, payload={"from": "eco", "to": "night", "batt_v": 4.12, "panel_v": 0.4})
    ev(5.5 * 60, "power_mode", node=solar, payload={"from": "night", "to": "eco", "batt_v": 4.04, "panel_v": 3.9})
    ev(2.2 * 60, "power_mode", node=solar, payload={"from": "eco", "to": "full", "batt_v": 4.16, "panel_v": 6.4})
    juno = DOGS[2]
    ev(3 * 60 + 12, "alert", "urgent", addr=juno.addr, payload={
        "title": "Juno may have left the yard", "about": "dog", "priority": 5,
        "message": f"No gateway has heard Juno for 5 min. Last heard {clock(3 * 60 + 17)} by Garden Shed "
                   "(-88 dBm). Gateways online: 3 of 3."})
    ev(3 * 60 + 3, "alert", addr=juno.addr, payload={
        "title": "Juno is back", "about": "dog", "priority": 3, "message": "Heard again after 14 min, by Kitchen."})
    ev(26 * 60 + 40, "alert", "warning", node=GATEWAYS[1].id, payload={
        "title": "Gateway Garage is offline", "about": "gateway", "priority": 4,
        "message": f"Not reporting since {clock(26 * 60 + 42)}. Dogs near it may not be "
                   "heard, and could be reported missing."})
    ev(26 * 60 + 25, "alert", node=GATEWAYS[1].id, payload={
        "title": "Gateway Garage is back", "about": "gateway", "priority": 3, "message": "Reporting again."})
    ev(4 * 60 + 52.9, "collar_check_failed", "warning", node=GATEWAYS[1].id, addr=juno.addr,   # job demo-2-5
       payload={"dog": "Juno", "reason": "timeout"})
    conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?,?)", (presence.CONFIG_KEY, json.dumps(
        {**presence.DEFAULTS, "enabled": True, "topic": "dogtrack-demo"})))
    seed_calibration(conn, now)
    backfill_positions(conn, now)
    if presence_now is not None:
        presence_now.watch_from = now
    if flush:
        flush()
    return True


CALIBRATION_SPOTS = [(0.20, 0.20), (0.32, 0.16), (0.46, 0.15), (0.60, 0.17), (0.72, 0.24), (0.20, 0.34),
                     (0.34, 0.30), (0.48, 0.30), (0.62, 0.32), (0.74, 0.38), (0.22, 0.47), (0.38, 0.46),
                     (0.52, 0.45), (0.66, 0.47)]


def seed_calibration(conn: sqlite3.Connection, now: int) -> None:
    """A finished calibration walk over the dog area (as if the collar had been left at each spot for a
    minute), so positions come from the radio map rather than the rough gateway centroid."""
    layout = json.dumps({g.id: [g.x, g.y] for g in GATEWAYS})
    rng = random.Random(3)
    for i, (x, y) in enumerate(CALIBRATION_SPOTS):
        started = now - 20 * 86_400_000 + i * 120_000
        fp = {}
        for g in GATEWAYS:
            rs = [r for r in (rssi_at(g, x, y, rng) for _ in range(36)) if r is not None]
            if rs:
                fp[g.id] = {"median": float(sorted(rs)[len(rs) // 2]), "n": len(rs)}
        conn.execute("INSERT INTO calib_points(addr, x, y, started, ends, status, rssi, layout) "
                     "VALUES (?,?,?,?,?,?,?,?)", (DOGS[0].addr, x, y, started, started + 60_000, "done",
                                                  json.dumps(fp), layout))


def backfill_positions(conn: sqlite3.Connection, now: int, hours: float = 6.0) -> int:
    """Position history for the heatmap: the same random walk, run fast, located the way the server does
    it (the radio map from the calibration walk, or the weighted gateway centroid without one), one row per
    dog every 10 s."""
    sim = Simulator(None, lambda: now, seed=11)
    sim.next_escape = math.inf
    pos = {g.id: (g.x, g.y) for g in sim.gateways}
    radio = calibration.MapCache().radio_map(conn)
    step = positioning.ESTIMATE_EVERY_S
    start = now - int(hours * 3_600_000)
    rows = 0
    for k in range(int(hours * 3600 / step)):
        sim.move(k * step, step)
        ts = start + k * step * 1000
        for d in sim.dogs:
            rssi = {}
            for g in sim.gateways:            # median of the ~6 adverts a gateway hears in 10 s
                rs = [r for r in (rssi_at(g, d.x, d.y, sim.rng) for _ in range(6)) if r is not None]
                if rs:
                    rssi[g.id] = float(sorted(rs)[len(rs) // 2])
            if not rssi:
                continue
            got = radio.locate(rssi) if radio else None
            x, y = got if got else positioning.centroid(rssi, pos)
            best = max(rssi, key=rssi.get)
            conn.execute("INSERT OR REPLACE INTO positions(ts, addr, x, y, nodes, best_node, best_rssi, method) "
                         "VALUES (?,?,?,?,?,?,?,?)", (ts, d.addr, round(x, 4), round(y, 4), len(rssi), best,
                                                      rssi[best], "calibration" if got else "centroid"))
            rows += 1
    return rows

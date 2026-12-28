"""REST API. Interactive docs at /docs.

All handlers are async so they run on the event-loop thread, which owns the SQLite connection; writes
join the ingest transaction and are committed by the 1 s flusher.

The port is meant to be reachable from the server itself only (DOGTRACK_HTTP_HOST 127.0.0.1, or a container
port published on 127.0.0.1): the UI is the Cockpit page, which reaches the API through Cockpit's bridge, so
everything here sits behind the Cockpit login. guard.py adds a Host check and requires a JSON content type
or an X-Requested-With header on every change. The read-only LAN view (public.py) passes a fixed set of
these GET endpoints through on its own port."""
from __future__ import annotations

import base64
import json
import sqlite3
import time

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from . import __version__, alerts, calibration, collars, nodeadmin, presence
from .ble.profiles import PROFILES
from .db import rows
from .util import now_ms

router = APIRouter(prefix="/api/v1")

DAY_S = 86_400
MAX_HOURS = 24 * 366          # history queries reach back at most a year (raw data is kept for far less)


def _conn(req: Request) -> sqlite3.Connection:
    return req.app.state.conn


def _json_cols(items: list[dict], *cols: str) -> list[dict]:
    for it in items:
        for c in cols:
            if isinstance(it.get(c), str):
                try:
                    it[c] = json.loads(it[c])
                except ValueError:
                    pass
    return items


@router.get("/health")
async def health(req: Request):
    st = req.app.state
    mq = st.mqtt
    return {
        "version": __version__,
        "demo": bool(st.settings.demo),
        "uptime_s": round(time.monotonic() - st.started, 1),
        "mqtt": {"connected": mq.connected if mq else False, "connects": mq.connects if mq else 0,
                 "received": mq.received if mq else 0, "dropped": mq.dropped if mq else 0,
                 "last_error": mq.last_error if mq else "disabled"},
        "queue": st.queue.qsize() if st.queue else 0,
        "ingest": dict(st.ingest.stats),
        "node_config_version": st.pusher.desired["version"] if st.pusher else None,
    }


@router.get("/nodes")
async def nodes(req: Request):
    conn, now = _conn(req), now_ms()
    out = _json_cols(rows(conn, "SELECT n.*, (s.node_id IS NOT NULL AND s.revoked_at IS NULL) AS adopted FROM nodes n "
                                "LEFT JOIN node_secrets s ON s.node_id = n.id ORDER BY n.id"), "telemetry", "power")
    for n in out:
        n["last_seen_age_s"] = round((now - n["last_seen"]) / 1000, 1) if n["last_seen"] else None
        n["devices_heard_60s"] = conn.execute(
            "SELECT count(*) FROM ble_device_nodes WHERE node_id=? AND last_seen > ?", (n["id"], now - 60_000)
        ).fetchone()[0]
    return out


@router.get("/nodes/{node_id}/devices")
async def node_devices(req: Request, node_id: str, max_age_s: int = Query(60, ge=1, le=30 * DAY_S)):
    conn, now = _conn(req), now_ms()
    return rows(conn,
                "SELECT n.*, d.name, d.profile, round((? - n.last_seen)/1000.0, 1) AS age_s FROM ble_device_nodes n "
                "JOIN ble_devices d USING(addr) WHERE n.node_id=? AND n.last_seen > ? ORDER BY n.rssi_avg DESC",
                (now, node_id, now - max_age_s * 1000))


@router.get("/node-config")
async def node_config(req: Request):
    return req.app.state.pusher.desired if req.app.state.pusher else {}


@router.get("/ble/devices")
async def ble_devices(req: Request, profile: str | None = Query(None, max_length=40),
                      max_age_s: int = Query(300, ge=1, le=30 * DAY_S), q: str | None = Query(None, max_length=40),
                      limit: int = Query(500, ge=1, le=5000)):
    conn, now = _conn(req), now_ms()
    sql = ("SELECT d.addr, d.addr_type, d.name, d.profile, d.first_seen, d.last_seen, d.decoded, "
           "round((? - d.last_seen)/1000.0, 1) AS age_s, "
           "(SELECT node_id FROM ble_device_nodes n WHERE n.addr=d.addr AND n.last_seen > ? "
           " ORDER BY n.rssi_avg DESC LIMIT 1) AS best_node, "
           "(SELECT max(rssi_avg) FROM ble_device_nodes n WHERE n.addr=d.addr AND n.last_seen > ?) AS best_rssi, "
           "(SELECT count(*) FROM ble_device_nodes n WHERE n.addr=d.addr AND n.last_seen > ?) AS nodes "
           "FROM ble_devices d WHERE d.last_seen > ?")
    params: list = [now, now - 60_000, now - 60_000, now - 60_000, now - max_age_s * 1000]
    if profile:
        sql += " AND d.profile = ?"
        params.append(profile)
    if q:
        sql += " AND (d.addr LIKE ? OR d.name LIKE ?)"
        params += [f"%{q}%", f"%{q}%"]
    sql += " ORDER BY best_rssi DESC NULLS LAST LIMIT ?"
    params.append(limit)
    return _json_cols(rows(conn, sql, params), "decoded")


@router.get("/ble/devices/{addr}")
async def ble_device(req: Request, addr: str):
    conn, now = _conn(req), now_ms()
    addr = addr.upper()
    d = rows(conn, "SELECT * FROM ble_devices WHERE addr=?", (addr,))
    if not d:
        raise HTTPException(404, "unknown device")
    dev = _json_cols(d, "decoded", "attributes")[0]
    dev["nodes"] = rows(conn, "SELECT *, round((? - last_seen)/1000.0, 1) AS age_s FROM ble_device_nodes "
                              "WHERE addr=? ORDER BY last_seen DESC", (now, addr))
    return dev


@router.get("/sightings")
async def sightings(req: Request, addr: str = Query(..., max_length=17), seconds: int = Query(60, ge=1, le=DAY_S)):
    conn, now = _conn(req), now_ms()
    return rows(conn, "SELECT ts, node_id, rssi FROM sightings_raw WHERE addr=? AND ts > ? ORDER BY ts",
                (addr.upper(), now - seconds * 1000))


@router.get("/sensors")
async def sensors(req: Request):
    conn, now = _conn(req), now_ms()
    out = rows(conn, "SELECT s.*, d.name AS ble_name FROM sensors s LEFT JOIN ble_devices d USING(addr) "
                     "ORDER BY s.addr")
    for s in _json_cols(out, "thresholds"):
        s["age_s"] = round((now - s["last_seen"]) / 1000, 1) if s["last_seen"] else None
    return out


@router.get("/sensors/{addr}/readings")
async def sensor_readings(req: Request, addr: str,
                          hours: float = Query(24, gt=0, le=MAX_HOURS, allow_inf_nan=False),
                          resolution: str = "raw"):
    conn, now = _conn(req), now_ms()
    since = now - int(hours * 3_600_000)
    if resolution == "1m":
        return rows(conn, "SELECT * FROM sensor_readings_1m WHERE addr=? AND ts_minute > ? ORDER BY ts_minute",
                    (addr.upper(), since))
    if resolution != "raw":
        raise HTTPException(400, "resolution must be raw or 1m")
    return rows(conn, "SELECT ts, counter, object, temp_c, humidity_pct, battery_pct, rssi_best, node_best, nodes "
                      "FROM sensor_readings WHERE addr=? AND ts > ? ORDER BY ts", (addr.upper(), since))


@router.get("/events")
async def events(req: Request, limit: int = Query(100, ge=1, le=1000), kind: str | None = Query(None, max_length=40)):
    conn = _conn(req)
    if kind:
        out = rows(conn, "SELECT * FROM events WHERE kind=? ORDER BY ts DESC LIMIT ?", (kind, limit))
    else:
        out = rows(conn, "SELECT * FROM events ORDER BY ts DESC LIMIT ?", (limit,))
    return _json_cols(out, "payload")


# ---- site: yard image, node placement, dogs, positions ------------------------------------------

MAX_IMAGE_BYTES = 8 * 1024 * 1024
POSITIONING_PROFILES = tuple(p.name for p in PROFILES if p.positioning)


def _image_type(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


class SiteImage(BaseModel):
    data_url: str = Field(max_length=(MAX_IMAGE_BYTES + 2) // 3 * 4 + 64,
                          description="data:image/...;base64,... (PNG, JPEG or WebP)")
    width: int = Field(gt=0, le=10000)
    height: int = Field(gt=0, le=10000)


class SitePatch(BaseModel):
    width_m: float | None = Field(default=None, gt=0, le=10000, allow_inf_nan=False,
                                  description="real width the yard image shows; null clears it")


class NodePatch(BaseModel):
    name: str | None = Field(default=None, max_length=40)
    x: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    y: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    clear_position: bool = False


class DogPatch(BaseModel):
    name: str = Field(min_length=1, max_length=40)


@router.get("/site")
async def site(req: Request):
    conn = _conn(req)
    r = rows(conn, "SELECT image IS NOT NULL AS has_image, image_type, width, height, width_m, updated "
                   "FROM site WHERE id=1")
    out = r[0] if r else {"has_image": 0, "image_type": None, "width": None, "height": None,
                          "width_m": None, "updated": None}
    cal = calibration.summary(conn, now_ms(), with_points=False, maps=req.app.state.maps)
    out["calibration"] = {k: cal[k] for k in ("active", "points_done", "min_points", "typical_error",
                                              "typical_error_m")}
    return out


@router.get("/site/image")
async def site_image(req: Request):
    """The yard image as a data URL (JSON), so it travels through Cockpit's text HTTP channel."""
    r = _conn(req).execute("SELECT image, image_type, updated FROM site WHERE id=1").fetchone()
    if not r or r["image"] is None:
        raise HTTPException(404, "no yard image yet")
    return {"data_url": f"data:{r['image_type']};base64,{base64.b64encode(r['image']).decode()}",
            "updated": r["updated"]}


@router.put("/site/image")
async def put_site_image(req: Request, body: SiteImage):
    head, sep, b64 = body.data_url.partition(",")
    if not sep or not head.startswith("data:image/") or not head.endswith(";base64"):
        raise HTTPException(400, "expected a base64 data URL of an image")
    try:
        data = base64.b64decode(b64, validate=True)
    except ValueError:
        raise HTTPException(400, "bad base64")
    if len(data) > MAX_IMAGE_BYTES:
        raise HTTPException(413, f"image larger than {MAX_IMAGE_BYTES // 1048576} MB")
    kind = _image_type(data)
    if not kind:
        raise HTTPException(400, "only PNG, JPEG or WebP images")
    _conn(req).execute(
        "INSERT INTO site(id, image, image_type, width, height, updated) VALUES (1,?,?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET image=excluded.image, image_type=excluded.image_type, "
        "width=excluded.width, height=excluded.height, updated=excluded.updated",
        (data, kind, body.width, body.height, now_ms()))
    return await site(req)


@router.patch("/site")
async def patch_site(req: Request, body: SitePatch):
    """Change only the fields given (`{"width_m": null}` clears the width)."""
    if "width_m" in body.model_fields_set:
        _conn(req).execute("INSERT INTO site(id, width_m, updated) VALUES (1,?,?) "
                           "ON CONFLICT(id) DO UPDATE SET width_m=excluded.width_m, updated=excluded.updated",
                           (body.width_m, now_ms()))
    return await site(req)


@router.patch("/nodes/{node_id}")
async def patch_node(req: Request, node_id: str, body: NodePatch):
    conn = _conn(req)
    if not conn.execute("SELECT 1 FROM nodes WHERE id=?", (node_id,)).fetchone():
        raise HTTPException(404, "unknown node")
    if (body.x is None) != (body.y is None):
        raise HTTPException(400, "give both x and y")
    if body.name is not None:
        conn.execute("UPDATE nodes SET name=? WHERE id=?", (body.name.strip() or None, node_id))
    if body.clear_position:
        conn.execute("UPDATE nodes SET x=NULL, y=NULL WHERE id=?", (node_id,))
    elif body.x is not None:
        conn.execute("UPDATE nodes SET x=?, y=? WHERE id=?", (round(body.x, 4), round(body.y, 4), node_id))
    return rows(conn, "SELECT id, name, x, y FROM nodes WHERE id=?", (node_id,))[0]


class StayAwakeBody(BaseModel):
    minutes: int = Field(30, ge=0, le=720, description="0 cancels")


@router.post("/nodes/{node_id}/stay-awake")
async def stay_awake(req: Request, node_id: str, body: StayAwakeBody):
    """Keep a solar/battery node (fw 0.5) from sleeping, e.g. before a firmware update. Sent now if the node
    is online, otherwise queued and sent the moment it next wakes (at most 15 min at night, an hour when
    its battery is low)."""
    try:
        return req.app.state.ingest.request_stay_awake(node_id, body.minutes, now_ms())
    except KeyError:
        raise HTTPException(404, "unknown node")


# ---- adopting gateways (nodeadmin.py). Not on the read-only port. ----------------------------------

class AdoptBody(BaseModel):
    host: str = Field(..., max_length=15, description="the node's IPv4 address on the LAN")
    current_token: str | None = Field(None, max_length=128,
                                      description="only for a node adopted elsewhere whose token this server lacks")


def _adopt_error(e: nodeadmin.AdoptError):
    return HTTPException(e.status, str(e))


@router.get("/gateways/scan")
async def gateways_scan(req: Request):
    """Look for blegw nodes on DOGTRACK_NODE_SUBNET (a few seconds)."""
    try:
        return await nodeadmin.scan(req.app.state)
    except nodeadmin.AdoptError as e:
        raise _adopt_error(e)


@router.post("/gateways/adopt")
async def gateways_adopt(req: Request, body: AdoptBody):
    """Give the node at `host` its own broker account and a new API access token. Also re-keys a node
    this server adopted before."""
    try:
        return await nodeadmin.adopt(req.app.state, body.host, body.current_token)
    except nodeadmin.AdoptError as e:
        raise _adopt_error(e)


@router.get("/nodes/{node_id}/token")
async def node_token(req: Request, node_id: str):
    """The node's API access token, for its own web page (http://<node>/) and scripts/ota_push.py."""
    r = _conn(req).execute("SELECT api_token, adopted_at FROM node_secrets WHERE node_id=?", (node_id,)).fetchone()
    if not r:
        raise HTTPException(404, "this server hasn't adopted that node")
    return {"node_id": node_id, "token": r["api_token"], "adopted_at": r["adopted_at"]}


@router.delete("/nodes/{node_id}/access")
async def node_revoke(req: Request, node_id: str):
    """Delete the broker account of a node this server adopted, so it can't connect any more (adopt it
    again to undo)."""
    try:
        await nodeadmin.revoke(req.app.state, node_id)
    except nodeadmin.AdoptError as e:
        raise _adopt_error(e)
    return {"node_id": node_id, "revoked": True}


@router.delete("/nodes/{node_id}")
async def node_delete(req: Request, node_id: str):
    """Take a retired node off the list: one that isn't adopted (any more) and isn't reporting. Its past
    readings and events are kept. It comes back if it connects again."""
    try:
        nodeadmin.delete(req.app.state, node_id)
    except nodeadmin.AdoptError as e:
        raise _adopt_error(e)
    return {"node_id": node_id, "deleted": True}


@router.get("/dogs")
async def dogs(req: Request):
    """Every collar seen, with its dog name, who hears it and its latest position estimate."""
    conn, now = _conn(req), now_ms()
    marks = ",".join("?" * len(POSITIONING_PROFILES)) or "''"
    out = _json_cols(rows(conn,
        f"SELECT d.addr, d.name AS ble_name, d.profile, d.decoded, d.first_seen, d.last_seen, g.name AS dog_name, "
        f"round((? - d.last_seen)/1000.0, 1) AS age_s FROM ble_devices d LEFT JOIN dogs g USING(addr) "
        f"WHERE d.profile IN ({marks}) ORDER BY coalesce(g.name, d.name, d.addr)",
        (now, *POSITIONING_PROFILES)), "decoded")
    for d in out:
        tid = (d.get("decoded") or {}).get("tracker_id")
        d["tracker_id"] = tid
        d["label"] = d["dog_name"] or tid or d["ble_name"] or d["addr"]
        d["sightings_60s"] = conn.execute("SELECT count(*) FROM sightings_raw WHERE addr=? AND ts > ?",
                                          (d["addr"], now - 60_000)).fetchone()[0]
        d["nodes"] = rows(conn,
            "SELECT node_id, last_rssi, rssi_avg, rate_per_min, round((? - last_seen)/1000.0, 1) AS age_s "
            "FROM ble_device_nodes WHERE addr=? ORDER BY rssi_avg DESC", (now, d["addr"]))
        p = rows(conn, "SELECT ts, x, y, nodes, best_node, best_rssi, round((? - ts)/1000.0, 1) AS age_s "
                       "FROM positions WHERE addr=? ORDER BY ts DESC LIMIT 1", (now, d["addr"]))
        d["position"] = p[0] if p else None
        d["presence"] = presence.presence_of(conn, d["addr"]) if d["dog_name"] else None
        d["collar"] = collars.collar_view(conn, d["addr"])
    return out


@router.put("/dogs/{addr}")
async def put_dog(req: Request, addr: str, body: DogPatch):
    conn, addr = _conn(req), addr.upper()
    if not conn.execute("SELECT 1 FROM ble_devices WHERE addr=?", (addr,)).fetchone():
        raise HTTPException(404, "unknown device")
    conn.execute("INSERT INTO dogs(addr, name) VALUES (?,?) ON CONFLICT(addr) DO UPDATE SET name=excluded.name",
                 (addr, body.name.strip()))
    return {"addr": addr, "name": body.name.strip()}


class WalkBody(BaseModel):
    minutes: int | None = Field(120, ge=5, le=720, description="null: away, with no time limit")


def _named_dog(conn, addr: str) -> str:
    addr = addr.upper()
    if not conn.execute("SELECT 1 FROM dogs WHERE addr=?", (addr,)).fetchone():
        raise HTTPException(404, "only a named dog can go on a walk")
    return addr


@router.post("/dogs/{addr}/walk")
async def start_walk(req: Request, addr: str, body: WalkBody):
    """Mute this dog's alerts while it's out on a walk, or (`{"minutes": null}`) away for longer. Ends by
    itself when the dog is heard back home."""
    conn = _conn(req)
    return presence.start_walk(conn, _named_dog(conn, addr), now_ms(), body.minutes)


@router.delete("/dogs/{addr}/walk")
async def end_walk(req: Request, addr: str):
    conn = _conn(req)
    return presence.end_walk(conn, _named_dog(conn, addr), now_ms())


@router.post("/dogs/{addr}/check")
async def check_collar(req: Request, addr: str):
    """Connect to the collar now and read its battery and firmware. The collar goes quiet for a few seconds."""
    try:
        return await req.app.state.collars.check_now(addr, now_ms())
    except collars.CheckRefused as e:
        raise HTTPException(409, str(e))


class CollarChecksBody(BaseModel):
    every_min: int | None = Field(None, ge=0, le=1440, description="0 turns scheduled checks off")
    low_battery_pct: int | None = Field(None, ge=5, le=50)


def _checks_view(conn) -> dict:
    return {
        "config": collars.get_config(conn),
        "recent": _json_cols(rows(conn,
            "SELECT j.id, j.addr, g.name AS dog_name, j.node_id, j.kind, j.requested, j.ended, j.status, j.reason, "
            "j.result FROM gatt_jobs j LEFT JOIN dogs g USING(addr) ORDER BY j.requested DESC LIMIT 30"), "result"),
    }


@router.get("/collar-checks")
async def collar_checks(req: Request):
    """Collar check settings and the last 30 checks."""
    return _checks_view(_conn(req))


@router.put("/collar-checks")
async def put_collar_checks(req: Request, body: CollarChecksBody):
    changes = body.model_dump(exclude_none=True)
    if 0 < changes.get("every_min", collars.MIN_EVERY_MIN) < collars.MIN_EVERY_MIN:
        raise HTTPException(422, f"Check every {collars.MIN_EVERY_MIN} minutes or more (or 0 for off).")
    conn = _conn(req)
    collars.set_config(conn, changes)
    req.app.state.collars.next_due.clear()      # re-plan with the new interval
    return _checks_view(conn)


class AlertsBody(BaseModel):
    enabled: bool | None = None
    ntfy_url: str | None = Field(None, max_length=200, pattern=r"^https?://[^\s/]+(/[^\s]*)?$")
    topic: str | None = Field(None, pattern=r"^[-_A-Za-z0-9]{0,64}$")
    token: str | None = Field(None, max_length=200, description='"" removes it; leave out to keep it')
    click_url: str | None = Field(None, max_length=300, pattern=r"^(https?://\S+)?$")
    absent_after_s: int | None = Field(None, ge=60, le=3600)
    remind_every_s: int | None = Field(None, ge=120, le=7200)
    max_reminders: int | None = Field(None, ge=0, le=10)
    gateway_after_s: int | None = Field(None, ge=60, le=3600)


def _alerts_view(req: Request) -> dict:
    conn = _conn(req)
    cfg = presence.get_config(conn)
    cfg["has_token"] = bool(presence.get_token(conn))
    return {
        "config": cfg,
        "delivery": req.app.state.notifier.status(),
        "recent": _json_cols(rows(conn, "SELECT * FROM events WHERE kind IN ('alert', 'alert_failed') "
                                        "ORDER BY ts DESC LIMIT 30"), "payload"),
    }


@router.get("/alerts")
async def get_alerts(req: Request):
    """Alert settings (never the access token itself), delivery status and the last 30 alerts."""
    return _alerts_view(req)


@router.put("/alerts")
async def put_alerts(req: Request, body: AlertsBody):
    conn = _conn(req)
    changes = body.model_dump(exclude_none=True)
    token = changes.pop("token", None)
    cfg = {**presence.get_config(conn), **changes}         # check everything before writing anything
    if cfg["enabled"] and not cfg["topic"]:
        raise HTTPException(422, "Set a topic before turning notifications on.")
    if token is not None:
        presence.set_token(conn, token.strip())
    presence.set_config(conn, changes)
    return _alerts_view(req)


@router.post("/alerts/test")
async def test_alert(req: Request):
    """Send one test notification now (even while notifications are off) and say whether it worked."""
    try:
        await req.app.state.notifier.send_now(alerts.Alert(
            "Dog Tracking test", "If you can read this, alerts reach this phone.", alerts.DEFAULT,
            ["dog"], "test"))
    except RuntimeError as e:
        raise HTTPException(502, f"Couldn't send it: {e}")
    return {"ok": True}


@router.get("/positions")
async def positions(req: Request, hours: float = Query(24, gt=0, le=24 * 31, allow_inf_nan=False),
                    addr: str | None = Query(None, max_length=17)):
    """Position estimates as compact rows per collar: {addr: [[ts, x, y], ...]}."""
    conn, now = _conn(req), now_ms()
    since = now - int(hours * 3_600_000)
    sql, params = "SELECT addr, ts, x, y FROM positions WHERE ts > ?", [since]
    if addr:
        sql += " AND addr=?"
        params.append(addr.upper())
    out: dict[str, list] = {}
    for r in conn.execute(sql + " ORDER BY ts", params):
        out.setdefault(r["addr"], []).append([r["ts"], r["x"], r["y"]])
    return out


# ---- calibration (calibration.py). Not on the read-only port. --------------------------------------

class CalibPointBody(BaseModel):
    addr: str = Field(..., max_length=17, description="the collar left at the spot")
    x: float = Field(..., ge=0, le=1, allow_inf_nan=False)
    y: float = Field(..., ge=0, le=1, allow_inf_nan=False)
    seconds: int = Field(calibration.RECORD_S, ge=10, le=120)


@router.get("/calibration")
async def calibration_get(req: Request):
    """Recorded spots, whether positions use them, a leave-one-out accuracy check and warnings."""
    return calibration.summary(_conn(req), now_ms(), maps=req.app.state.maps)


@router.post("/calibration/points")
async def calibration_add(req: Request, body: CalibPointBody):
    """Start recording a fingerprint: the collar `addr` is lying at (x, y) for the next `seconds`."""
    conn, now, addr = _conn(req), now_ms(), body.addr.upper()
    calibration.finalize_due(conn, now)
    busy = calibration.recording(conn)
    if busy:
        raise HTTPException(409, f"Still recording the last spot ({max(0, busy['ends'] - now) // 1000 + 1} s to go).")
    marks = ",".join("?" * len(POSITIONING_PROFILES)) or "''"
    if not conn.execute(f"SELECT 1 FROM ble_devices WHERE addr=? AND profile IN ({marks})",
                        (addr, *POSITIONING_PROFILES)).fetchone():
        raise HTTPException(404, "unknown collar")
    if not conn.execute("SELECT 1 FROM sightings_raw WHERE addr=? AND ts > ? LIMIT 1", (addr, now - 60_000)).fetchone():
        raise HTTPException(409, "No gateway has heard that collar in the last minute. Is it switched on?")
    return calibration.start(conn, addr, body.x, body.y, now, body.seconds)


@router.delete("/calibration/points/{pid}")
async def calibration_delete(req: Request, pid: int):
    conn = _conn(req)
    if not conn.execute("DELETE FROM calib_points WHERE id=?", (pid,)).rowcount:
        raise HTTPException(404, "no such spot")
    return {"deleted": pid}


@router.delete("/calibration")
async def calibration_clear(req: Request):
    """Start over: delete every recorded spot (positions fall back to the gateway centroid)."""
    conn = _conn(req)
    n = conn.execute("DELETE FROM calib_points").rowcount
    conn.execute("INSERT INTO events(ts, kind, severity, payload) VALUES (?, 'calibration_cleared', 'info', ?)",
                 (now_ms(), json.dumps({"spots": n})))
    return {"deleted": n}

"""Collar checks: a short Bluetooth connection to each named dog's collar, through the gateway that hears it
best, to read its battery level and firmware (a scripted GATT session on the gateway, see gatt/req).

A connection silences the collar for every gateway for the length of the check (a few seconds) plus a few
seconds after, so the scheduler is careful:

- one check at a time, each collar at most every `every_min` minutes (0 turns checks off),
- only while the dog is at home (presence state "home") and was heard in the last HEARD_WITHIN_MS, never
  while it's missing or on a walk: a check must never blind the system during a possible escape,
- through an online gateway with firmware MIN_FW or later that heard the collar in the last NODE_HEARD_MS,
  best average signal first.

A regular connection may also stop a collar that isn't registered with its vendor's service from switching
itself off after many hours of only being listened to. That is an observation being tested, not documented
collar behaviour.

Each check is a row in `gatt_jobs`. The latest results go into the collar's `ble_devices.attributes`:
battery_pct, battery_at, fw_rev and `check` {at, ok, reason, node_id, ms}. A failed check is a
`collar_check_failed` event; a battery at or below `low_battery_pct` raises one alert each time it drops
below that level.
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import sqlite3
from typing import Callable

from .alerts import DEFAULT, Alert, log_alert
from .db import get_json_config, update_json_config
from .util import Publish, parse_version, version_str

log = logging.getLogger("dogtrack.collars")

CONFIG_KEY = "collar_checks"
DEFAULTS = {"every_min": 60, "low_battery_pct": 20}
MIN_EVERY_MIN = 10            # scheduled checks at most this often (every_min 0 turns them off)
MIN_FW = (0, 4, 0)            # first gateway firmware with GATT sessions
TTL_S = 12                    # hard limit the gateway enforces on the whole session
CONNECT_MS = 6000
ANSWER_GRACE_MS = 15_000      # no result this long after the TTL -> count it as failed
HEARD_WITHIN_MS = 20_000      # the dog must have been heard this recently (by any gateway)
NODE_HEARD_MS = 30_000        # ... and the chosen gateway this recently
RETRY_FAILED_MS = 10 * 60_000
RETRY_NOT_NOW_MS = 60_000     # dog not home / not heard / no gateway: look again in a minute
BATTERY, FW_REV = "2a19", "2a26"


class CheckRefused(Exception):
    """The check can't run now (reason is a short sentence for the page)."""


def get_config(conn: sqlite3.Connection) -> dict:
    return get_json_config(conn, CONFIG_KEY, DEFAULTS)


def set_config(conn: sqlite3.Connection, changes: dict) -> dict:
    return update_json_config(conn, CONFIG_KEY, DEFAULTS, changes)


def attributes(conn: sqlite3.Connection, addr: str) -> dict:
    r = conn.execute("SELECT attributes FROM ble_devices WHERE addr=?", (addr,)).fetchone()
    try:
        return json.loads(r["attributes"]) if r and r["attributes"] else {}
    except ValueError:
        return {}


def collar_view(conn: sqlite3.Connection, addr: str) -> dict:
    """What the page shows about a collar's last check."""
    a = attributes(conn, addr)
    return {k: a.get(k) for k in ("battery_pct", "battery_at", "fw_rev", "check")}


def decode(results) -> dict:
    """Battery and firmware from a GATT script's results. Anything malformed is skipped, never raised."""
    out = {}
    for r in results if isinstance(results, list) else ():
        if not isinstance(r, dict) or r.get("op") != "read" or not r.get("ok"):
            continue
        chr_, value = r.get("chr"), r.get("value")
        if not isinstance(chr_, str) or not isinstance(value, str):
            continue
        try:
            raw = bytes.fromhex(value)
        except ValueError:
            continue
        if chr_.lower() == BATTERY and raw:
            out["battery_pct"] = raw[0]
        elif chr_.lower() == FW_REV and raw:
            out["fw_rev"] = raw.decode("ascii", "replace").strip("\x00 ")
    return out


class Collars:
    def __init__(self, conn: sqlite3.Connection, publish: Publish | None = None,
                 on_alerts: Callable[[list[Alert]], None] | None = None):
        self.conn = conn
        self.publish = publish            # None: not connected to the gateways (no MQTT)
        self.on_alerts = on_alerts        # called with alerts (low battery) to deliver them
        self.pending: dict[str, dict] = {}            # session -> {addr, node_id, started, future}
        self.next_due: dict[str, int] = {}

    # ---- choosing --------------------------------------------------------------------------

    def _dog_name(self, addr: str) -> str | None:
        r = self.conn.execute("SELECT name FROM dogs WHERE addr=?", (addr,)).fetchone()
        return r["name"] if r else None

    def pick_node(self, addr: str, now: int) -> str | None:
        rows = self.conn.execute(
            "SELECT dn.node_id, n.fw FROM ble_device_nodes dn JOIN nodes n ON n.id = dn.node_id "
            "WHERE dn.addr=? AND dn.last_seen > ? AND n.state='online' ORDER BY dn.rssi_avg DESC",
            (addr, now - NODE_HEARD_MS)).fetchall()
        for r in rows:
            if parse_version(r["fw"]) >= MIN_FW:
                return r["node_id"]
        return None

    def _refusal(self, addr: str, now: int) -> str | None:
        if not self.publish:
            return "The server isn't connected to the gateways."
        if self.pending:
            return "Another collar check is running."
        p = self.conn.execute("SELECT state FROM dog_presence WHERE addr=?", (addr,)).fetchone()
        if p and p["state"] != "home":
            return "Only while the dog is at home (not missing or on a walk)."
        r = self.conn.execute("SELECT last_seen FROM ble_devices WHERE addr=?", (addr,)).fetchone()
        if not r or not r["last_seen"] or now - r["last_seen"] > HEARD_WITHIN_MS:
            return f"The collar hasn't been heard in the last {HEARD_WITHIN_MS // 1000} seconds."
        return None

    # ---- starting --------------------------------------------------------------------------

    def start(self, addr: str, now: int, kind: str = "scheduled") -> str:
        addr = addr.upper()
        if not self._dog_name(addr):
            raise CheckRefused("Only a named dog's collar can be checked.")
        why = self._refusal(addr, now)
        if why:
            raise CheckRefused(why)
        node = self.pick_node(addr, now)
        if not node:
            raise CheckRefused(f"No gateway with firmware {version_str(MIN_FW)} or later hears this collar right now.")
        r = self.conn.execute("SELECT addr_type FROM ble_devices WHERE addr=?", (addr,)).fetchone()
        session = secrets.token_hex(6)
        req = {"op": "open", "session": session, "ttl_s": TTL_S, "connect_ms": CONNECT_MS,
               "target": {"addr": addr, "type": (r["addr_type"] if r and r["addr_type"] in ("random", "public")
                                                 else "random")},
               "script": [{"op": "read", "chr": BATTERY}, {"op": "read", "chr": FW_REV}]}
        if not self.publish(f"blegw/v1/{node}/gatt/req", json.dumps(req), False, 1):
            raise CheckRefused("Couldn't send the request to the gateway.")
        self.conn.execute("INSERT INTO gatt_jobs(id, addr, node_id, kind, requested, status) VALUES (?,?,?,?,?,?)",
                          (session, addr, node, kind, now, "sent"))
        self.pending[session] = {"addr": addr, "node_id": node, "started": now, "future": None}
        log.info("collar check %s: %s via %s (%s)", session, addr, node, kind)
        return session

    async def check_now(self, addr: str, now: int) -> dict:
        session = self.start(addr, now, "manual")
        fut = asyncio.get_running_loop().create_future()
        self.pending[session]["future"] = fut
        try:
            return await asyncio.wait_for(fut, TTL_S + ANSWER_GRACE_MS / 1000)
        except asyncio.TimeoutError:
            return {"ok": False, "reason": "no_answer", "session": session}

    # ---- results ---------------------------------------------------------------------------

    def on_result(self, node: str, d: dict, now: int) -> None:
        """A gateway's gatt/evt for one of our sessions. The result is read and checked before anything is
        written, and a waiting check_now() always gets an answer, even for a malformed result."""
        session = str(d.get("session", ""))
        p = self.pending.pop(session, None)
        out = None
        try:
            out = self._finish(session, node, d, now)
        finally:
            fut = p["future"] if p else None
            if fut and not fut.done():
                fut.set_result(out or {"ok": False, "reason": "bad_result", "session": session, "node_id": node})

    def _finish(self, session: str, node: str, d: dict, now: int) -> dict | None:
        job = self.conn.execute("SELECT addr, node_id FROM gatt_jobs WHERE id=?", (session,)).fetchone()
        if not job:
            log.info("gatt result for an unknown session %r from %s", session, node)
            return None
        addr = job["addr"]
        ok = bool(d.get("ok"))
        reason = str(d.get("reason") or ("done" if ok else "failed"))[:80]
        values = decode(d.get("results"))
        ms = d.get("duration_ms") if isinstance(d.get("duration_ms"), (int, float)) else None
        self.conn.execute("UPDATE gatt_jobs SET ended=?, status=?, reason=?, result=? WHERE id=?",
                          (now, "done" if ok else "failed", reason, json.dumps(d), session))
        if ok and "battery_pct" not in values:
            reason = "battery_not_read"
        out = {"ok": ok and "battery_pct" in values, "reason": reason, "session": session, "node_id": node,
               "ms": ms, **values}
        self._store(addr, node, now, out, values)
        cfg = get_config(self.conn)
        self.next_due[addr] = now + (cfg["every_min"] * 60_000 if out["ok"] else RETRY_FAILED_MS)
        return out

    def _store(self, addr: str, node: str, now: int, out: dict, values: dict) -> None:
        a = attributes(self.conn, addr)
        prev = a.get("battery_pct")
        a["check"] = {"at": now, "ok": out["ok"], "reason": out["reason"], "node_id": node, "ms": out.get("ms")}
        if "battery_pct" in values:
            a["battery_pct"], a["battery_at"] = values["battery_pct"], now
        if "fw_rev" in values:
            a["fw_rev"] = values["fw_rev"]
        self.conn.execute("UPDATE ble_devices SET attributes=? WHERE addr=?", (json.dumps(a), addr))
        name = self._dog_name(addr) or addr
        if not out["ok"]:
            self.conn.execute("INSERT INTO events(ts, kind, severity, node_id, addr, payload) VALUES (?,?,?,?,?,?)",
                              (now, "collar_check_failed", "warning", node, addr,
                               json.dumps({"dog": name, "reason": out["reason"]})))
            return
        low = get_config(self.conn)["low_battery_pct"]
        pct = values["battery_pct"]
        if pct <= low and (prev is None or prev > low):
            alert = Alert(f"{name}'s collar battery is low", f"{name}'s collar is at {pct} %. Charge it soon.",
                          DEFAULT, ["battery"], "collar", addr=addr)
            log_alert(self.conn, alert, now)
            if self.on_alerts:
                self.on_alerts([alert])

    # ---- scheduler (called every few seconds) ----------------------------------------------

    def tick(self, now: int) -> None:
        for session, p in list(self.pending.items()):
            if now - p["started"] > TTL_S * 1000 + ANSWER_GRACE_MS:
                self.on_result(p["node_id"], {"session": session, "ok": False, "reason": "no_answer"}, now)
        cfg = get_config(self.conn)
        if self.pending or not self.publish or cfg["every_min"] <= 0:
            return
        for r in self.conn.execute("SELECT g.addr, d.attributes FROM dogs g JOIN ble_devices d USING(addr) "
                                   "ORDER BY g.name").fetchall():
            addr = r["addr"]
            if addr not in self.next_due:
                try:
                    last = (json.loads(r["attributes"] or "{}").get("check") or {}).get("at") or 0
                except ValueError:
                    last = 0
                self.next_due[addr] = last + cfg["every_min"] * 60_000
            if now < self.next_due[addr]:
                continue
            try:
                self.start(addr, now)
                return                      # one at a time
            except CheckRefused as e:
                log.debug("collar check for %s postponed: %s", addr, e)
                self.next_due[addr] = now + RETRY_NOT_NOW_MS

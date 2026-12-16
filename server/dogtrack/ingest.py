"""MQTT ingest: node status/telemetry, track batches and census -> SQLite.

Topics handled (all under blegw/v1/{node}/): status, telemetry, adv, census, cmd/result, gatt/evt (handed
to `on_gatt`, i.e. collars.Collars.on_result). BLE addresses are stored upper case.
Everything runs on the asyncio thread; writes accumulate in one transaction that flush() commits.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from collections import Counter
from typing import Callable, Iterable

from .ble import adparse
from .ble.profiles import BY_NAME, Profile, identify
from .nodeconfig import NodeConfigPusher
from .util import Publish, now_ms

log = logging.getLogger("dogtrack.ingest")

SENSOR_DEDUP_S = 120          # MiBeacon counters wrap every 256 frames (~8 min), so this is safe
STALE_NODE_S = 120            # no message at all for this long -> node marked stale
# A sleeping node (fw 0.5 power.c) is overdue this long after its wake time: boot + Wi-Fi + MQTT take
# seconds, but the ESP32's sleep timer runs on an RC clock that can drift by several percent.
WAKE_GRACE_S = 120
WAKE_GRACE_FRAC = 0.10
STAY_AWAKE_MAX_MIN = 720      # the firmware's limit
# Messages the node queued before its sleep notice (telemetry, adv batches) can reach us just after it.
# A real wake comes at least a minute later (the firmware's MIN_SLEEP_S), so anything this soon after
# the notice is that tail, not a wake: it must not flip the node back to online (it would then go stale
# and raise a false "offline" alert two minutes later).
SLEEP_TAIL_MS = 15_000


def wake_deadline(sleep_until: int, power: dict) -> int:
    """When a node that said it sleeps until `sleep_until` becomes overdue: WAKE_GRACE_S plus WAKE_GRACE_FRAC
    of its sleep (`power["sleep_s"]`, from its last sleep notice) later."""
    sleep_s = int(power.get("sleep_s") or 0)
    return int(sleep_until + WAKE_GRACE_S * 1000 + WAKE_GRACE_FRAC * sleep_s * 1000)


def parse_power(raw: str | None) -> dict:
    try:
        p = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return p if isinstance(p, dict) else {}


class Ingest:
    def __init__(self, conn: sqlite3.Connection, pusher: NodeConfigPusher | None = None,
                 publish: Publish | None = None):
        self.conn = conn
        self.pusher = pusher
        self.publish = publish                # for node commands (stay_awake)
        self.on_gatt: Callable[[str, dict, int], None] | None = None   # on_gatt(node, result, now) for gatt/evt
        self.stats: Counter = Counter()
        self._profile: dict[str, str | None] = {
            r["addr"]: r["profile"] for r in conn.execute("SELECT addr, profile FROM ble_devices")}
        self._has_payload: set[str] = {
            r["addr"] for r in conn.execute("SELECT addr FROM ble_devices WHERE payload IS NOT NULL")}
        nodes = conn.execute("SELECT id, state, last_seen FROM nodes").fetchall()
        self._node_state: dict[str, str] = {r["id"]: r["state"] for r in nodes}
        # Last message per node. Seeded from the database, so a node recorded online that stays quiet after
        # a server restart still goes stale.
        self._node_last: dict[str, int] = {r["id"]: r["last_seen"] for r in nodes if r["last_seen"]}
        self._heard: set[str] = set()         # nodes heard from since the server started
        self._sleep_at: dict[str, int] = {}   # when each node's last sleep notice arrived (server clock)
        self._seq: dict[str, int] = {
            r["id"]: r["adv_seq"] for r in conn.execute("SELECT id, adv_seq FROM nodes") if r["adv_seq"]}
        self._sensor_seen: dict[tuple, tuple[int, int, int]] = {}   # (addr, counter, object) -> (row, rssi, ts)

    # ---- entry point -------------------------------------------------------------------

    def handle(self, topic: str, payload: bytes, retained: bool = False, recv_ms: int | None = None) -> None:
        now = recv_ms or now_ms()
        parts = topic.split("/")
        if len(parts) < 4 or parts[0] != "blegw" or parts[1] != "v1":
            self.stats["ignored_topic"] += 1
            return
        node, kind = parts[2], "/".join(parts[3:])
        if not payload:                       # cleared retained message
            return
        try:
            d = json.loads(payload)
        except ValueError:
            self.stats["bad_json"] += 1
            log.warning("bad JSON on %s", topic)
            return
        if not isinstance(d, dict):
            self.stats["bad_message"] += 1
            log.warning("could not process %s: not a JSON object", topic)
            return
        self.stats[f"msg_{kind}"] += 1
        if node not in self._heard and kind != "cmd/result":
            self._heard.add(node)
            self._resync(node)                # first message from this node since the server started
        try:
            if kind == "status":
                self._status(node, d, retained, now)
            elif kind == "telemetry":
                if self._sleep_tail(node, now):
                    return
                self._touch_node(node, now)
                self.conn.execute("UPDATE nodes SET telemetry=?, fw=coalesce(?, fw) WHERE id=?",
                                  (json.dumps(d), d.get("fw"), node))
                if isinstance(d.get("power"), dict):
                    self._power(node, d["power"], now)
            elif kind == "adv":
                self._touch_node(node, now)
                self._adv(node, d, now)
            elif kind == "census":
                self._touch_node(node, now)
                self._census(node, d, now)
            elif kind == "cmd/result":
                self._touch_node(node, now)
                self._cmd_result(node, d, now)
            elif kind == "gatt/evt":
                self._touch_node(node, now)
                if isinstance(d.get("addr"), str):
                    d["addr"] = d["addr"].upper()
                if self.on_gatt:
                    self.on_gatt(node, d, now)
            # config / cmd / gatt/req are our own outgoing topics: ignore
        except (KeyError, TypeError, ValueError) as e:
            self.stats["bad_message"] += 1
            log.warning("could not process %s: %s", topic, e)

    def flush(self) -> None:
        self.conn.execute("COMMIT")
        self.conn.execute("BEGIN")

    def forget_devices(self, addrs: Iterable[str]) -> None:
        """Drop cached state for devices deleted from the database (maintenance.retention)."""
        gone = set(addrs)
        for addr in gone:
            self._profile.pop(addr, None)
            self._has_payload.discard(addr)
        self._sensor_seen = {k: v for k, v in self._sensor_seen.items() if k[0] not in gone}

    def forget_node(self, node: str) -> None:
        """Drop cached state for a node deleted from the database (nodeadmin.delete)."""
        for cache in (self._node_state, self._node_last, self._sleep_at, self._seq):
            cache.pop(node, None)
        self._heard.discard(node)

    # ---- nodes -------------------------------------------------------------------------

    def _event(self, kind: str, severity: str, ts: int, node: str | None = None, addr: str | None = None,
               payload: dict | None = None) -> None:
        self.conn.execute("INSERT INTO events(ts, kind, severity, node_id, addr, payload) VALUES (?,?,?,?,?,?)",
                          (ts, kind, severity, node, addr, json.dumps(payload) if payload is not None else None))
        log.info("event %s %s %s %s", kind, node or "", addr or "", payload if payload else "")

    def _cmd_result(self, node: str, d: dict, now: int) -> None:
        ok = bool(d.get("ok"))
        kind = "config_rejected" if d.get("source") == "config" else "cmd_result"
        if str(d.get("id", "")).startswith("stay-"):
            kind = "stay_awake"
            # Delivered (or refused): either way, don't send it again on the next wake. Only the result for
            # the latest request clears it.
            self.conn.execute("UPDATE nodes SET stay_awake_min=NULL, stay_awake_req=NULL "
                              "WHERE id=? AND 'stay-' || stay_awake_req = ?", (node, str(d["id"])))
        self._event(kind, "info" if ok else "warning", now, node=node, payload=d)

    def _sleep_tail(self, node: str, now: int) -> bool:
        """True for a message that arrived just after the node's sleep notice (sent before it, delivered late)."""
        if self._node_state.get(node) == "sleeping" and 0 <= now - self._sleep_at.get(node, -SLEEP_TAIL_MS - 1) <= SLEEP_TAIL_MS:
            self.stats["sleep_tail"] += 1
            return True
        return False

    def _touch_node(self, node: str, now: int) -> None:
        if self._sleep_tail(node, now):
            return
        self._node_last[node] = now
        if node not in self._node_state:
            self.conn.execute("INSERT INTO nodes(id, state, first_seen, last_seen, state_since) VALUES (?,?,?,?,?) "
                              "ON CONFLICT(id) DO NOTHING", (node, "online", now, now, now))
            self._node_state[node] = "online"
        elif self._node_state[node] == "stale":
            self._set_state(node, "online", now, "node_recovered", "info")
        elif self._node_state[node] == "sleeping":
            self._set_state(node, "online", now, None)     # awake again (its status may come later)
        self.conn.execute("UPDATE nodes SET last_seen=? WHERE id=?", (now, node))

    def _set_state(self, node: str, state: str, now: int, event: str | None, severity: str = "info") -> None:
        self._node_state[node] = state
        self.conn.execute("UPDATE nodes SET state=?, state_since=? WHERE id=?", (state, now, node))
        if event:
            self._event(event, severity, now, node=node)

    def _status(self, node: str, d: dict, retained: bool, now: int) -> None:
        state = d.get("state", "online")
        prev = self._node_state.get(node)
        self.conn.execute(
            "INSERT INTO nodes(id, name, ip, fw, cfg_version, state, boot, first_seen, last_seen, state_since) "
            "VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
            "ip=coalesce(excluded.ip, ip), fw=coalesce(excluded.fw, fw), "
            "cfg_version=coalesce(excluded.cfg_version, cfg_version), boot=coalesce(excluded.boot, boot), "
            "name=coalesce(name, excluded.name)",
            (node, d.get("name") or None, d.get("ip"), d.get("fw"), d.get("cfg"), state, d.get("boot"),
             now, now, now))
        if state == "online":
            self._node_last[node] = now
            self.conn.execute("UPDATE nodes SET last_seen=? WHERE id=?", (now, node))
        if state == "sleeping":
            self._sleeping(node, d, retained, now)
            if not retained:
                self._sleep_at[node] = now
        if prev != state:
            # On startup the broker replays retained statuses; only log a transition we actually saw.
            # Going to sleep and waking from it are routine (every 15 min at night): no event. Mode
            # changes (dusk, dawn, low battery) are logged by _power instead.
            ev = None
            if (prev is not None or not retained) and state != "sleeping" and prev != "sleeping":
                ev = ("node_online", "info") if state == "online" else ("node_offline", "warning")
            self._set_state(node, state, now, ev[0] if ev else None, ev[1] if ev else "info")
        if state == "online" and not retained:
            self._send_stay_awake(node)
        if state == "online" and self.pusher and self.pusher.check(node, d.get("cfg")):
            self._event("config_pushed", "info", now, node=node,
                        payload={"from": d.get("cfg"), "to": self.pusher.desired["version"]})

    # ---- solar/battery nodes (fw 0.5 power.c) ----------------------------------------------------

    def _sleeping(self, node: str, d: dict, retained: bool, now: int) -> None:
        """{"state":"sleeping","mode","until","sleep_s","batt_v","panel_v","wakes"} just before deep sleep."""
        sleep_s = int(d.get("sleep_s") or 0)
        if retained:
            # Replayed at server start: published earlier, so trust the node's own wake time if it has one.
            until = int(d.get("until") or 0) or None
            if until is None:
                r = self.conn.execute("SELECT sleep_until FROM nodes WHERE id=?", (node,)).fetchone()
                until = (r["sleep_until"] if r else None) or now + sleep_s * 1000
        else:
            until = now + sleep_s * 1000          # server clock: the node's may be unset or off
        self.conn.execute("UPDATE nodes SET sleep_until=? WHERE id=?", (until, node))
        info = {k: d[k] for k in ("mode", "batt_v", "panel_v", "wakes", "sleep_s") if k in d}
        if "mode" in info:
            self._power(node, info, now, asleep=True)

    def _power(self, node: str, p: dict, now: int, asleep: bool = False) -> None:
        r = self.conn.execute("SELECT power, power_mode FROM nodes WHERE id=?", (node,)).fetchone()
        prev_mode = r["power_mode"] if r else None
        merged = parse_power(r["power"]) if r else {}
        merged.update(p)
        merged.pop("missed_wake", None)            # it's reporting, so it did wake
        merged["asleep"] = asleep
        merged["t"] = now
        mode = p.get("mode") or prev_mode
        self.conn.execute("UPDATE nodes SET power=?, power_mode=? WHERE id=?", (json.dumps(merged), mode, node))
        if mode != prev_mode and prev_mode is not None and mode != "off":
            sev = "warning" if mode == "survival" else "info"
            self._event("power_mode", sev, now, node=node,
                        payload={"from": prev_mode, "to": mode, "batt_v": merged.get("batt_v"),
                                 "panel_v": merged.get("panel_v")})

    def request_stay_awake(self, node: str, minutes: int, now: int) -> dict:
        """Keep a node awake for `minutes` (0 cancels). Sent now if it's online, otherwise when it next wakes."""
        if not self.conn.execute("SELECT 1 FROM nodes WHERE id=?", (node,)).fetchone():
            raise KeyError(node)
        minutes = max(0, min(int(minutes), STAY_AWAKE_MAX_MIN))
        state = self._node_state.get(node)
        if minutes == 0 and state != "online":
            # Nothing to cancel on a node that's asleep: just drop the queued request.
            self.conn.execute("UPDATE nodes SET stay_awake_min=NULL, stay_awake_req=NULL WHERE id=?", (node,))
            return {"node_id": node, "minutes": 0, "sent": False, "queued": False}
        self.conn.execute("UPDATE nodes SET stay_awake_min=?, stay_awake_req=? WHERE id=?", (minutes, now, node))
        sent = state == "online" and self._send_stay_awake(node)
        return {"node_id": node, "minutes": minutes, "sent": sent, "queued": not sent}

    def _send_stay_awake(self, node: str) -> bool:
        r = self.conn.execute("SELECT stay_awake_min, stay_awake_req FROM nodes WHERE id=?", (node,)).fetchone()
        if not r or r["stay_awake_min"] is None or not self.publish:
            return False
        # The id carries the request time, so a result for an older request can't be mistaken for a newer one.
        cmd = {"id": f"stay-{r['stay_awake_req']}", "op": "stay_awake", "args": {"minutes": r["stay_awake_min"]}}
        ok = self.publish(f"blegw/v1/{node}/cmd", json.dumps(cmd, separators=(",", ":")), False, 1)
        self.stats["stay_awake_sent"] += 1
        return ok is not False

    def check_stale(self, now: int | None = None) -> None:
        now = now or now_ms()
        for node, state in list(self._node_state.items()):
            last = self._node_last.get(node)
            if state == "online" and last and now - last > STALE_NODE_S * 1000:
                self._set_state(node, "stale", now, "node_silent", "warning")
            elif state == "sleeping":
                r = self.conn.execute("SELECT sleep_until, power FROM nodes WHERE id=?", (node,)).fetchone()
                if not r or not r["sleep_until"]:
                    continue
                if now > wake_deadline(r["sleep_until"], parse_power(r["power"])):
                    self._set_state(node, "stale", now, "node_missed_wake", "warning")
                    self.conn.execute("UPDATE nodes SET power=json_set(coalesce(power,'{}'), '$.missed_wake', 1) "
                                      "WHERE id=?", (node,))

    def _resync(self, node: str) -> None:
        if self.pusher and self.pusher.resync(node):
            self.stats["resync_requests"] += 1
            log.info("asked %s to resend device payloads", node)

    # ---- BLE devices -------------------------------------------------------------------

    def _profile_of(self, addr: str) -> Profile | None:
        name = self._profile.get(addr)
        return BY_NAME.get(name) if name else None

    def _update_payload(self, addr: str, addr_type: str | None, payload_hex: str, phash: str | None,
                        ts: int) -> tuple[Profile | None, dict | None]:
        ad = adparse.parse(payload_hex)
        prof = identify(ad)
        decoded = prof.decode(ad) if prof else None
        # Keep the name across adverts that don't carry one
        self.conn.execute(
            "INSERT INTO ble_devices(addr, addr_type, name, profile, first_seen, last_seen, payload, payload_hash, decoded) "
            "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(addr) DO UPDATE SET "
            "addr_type=coalesce(excluded.addr_type, addr_type), name=coalesce(excluded.name, name), "
            "profile=coalesce(excluded.profile, profile), last_seen=max(coalesce(last_seen,0), excluded.last_seen), "
            "payload=excluded.payload, payload_hash=excluded.payload_hash, "
            "decoded=coalesce(excluded.decoded, decoded)",
            (addr, addr_type, ad.name, prof.name if prof else None, ts, ts, payload_hex, phash,
             json.dumps(decoded) if decoded else None))
        self._has_payload.add(addr)
        if prof:
            self._profile[addr] = prof.name
        else:
            self._profile.setdefault(addr, None)
        return prof, decoded

    def _seen(self, addr: str, ts: int, addr_type: str | None = None, name: str | None = None) -> None:
        self.conn.execute(
            "INSERT INTO ble_devices(addr, addr_type, name, first_seen, last_seen) VALUES (?,?,?,?,?) "
            "ON CONFLICT(addr) DO UPDATE SET addr_type=coalesce(excluded.addr_type, addr_type), "
            "name=coalesce(excluded.name, name), last_seen=max(coalesce(last_seen,0), excluded.last_seen)",
            (addr, addr_type, name, ts, ts))
        self._profile.setdefault(addr, None)

    # ---- track tier ----------------------------------------------------------------------

    def _adv(self, node: str, d: dict, now: int) -> None:
        seq = int(d["seq"])
        last = self._seq.get(node)
        lost = 0
        if last is not None and seq > last + 1:
            lost = seq - last - 1
        self._seq[node] = seq             # a lower seq means the node rebooted: just restart counting
        t0 = int(d.get("t0") or 0)
        if not d.get("synced") or not t0:
            t0 = now
        samples = d.get("s", [])
        self.conn.execute("UPDATE nodes SET adv_seq=?, adv_batches=adv_batches+1, adv_lost=adv_lost+?, "
                          "samples=samples+? WHERE id=?", (seq, lost, len(samples), node))
        if lost:
            self.stats["adv_lost"] += lost
            if lost >= 5:
                self._event("adv_gap", "warning", now, node=node, payload={"lost_batches": lost, "seq": seq})

        for s in samples:
            addr, rssi = str(s["a"]).upper(), int(s["r"])
            ts = t0 + int(s.get("dt", 0))
            prof, decoded = (None, None)
            if "p" in s:
                prof, decoded = self._update_payload(addr, s.get("t"), s["p"], s.get("h"), ts)
            else:
                prof = self._profile_of(addr)
                self._seen(addr, ts)
                if addr not in self._has_payload:
                    self._resync(node)
            self.conn.execute(
                "INSERT INTO ble_device_nodes(addr, node_id, last_rssi, rssi_avg, last_seen, total) "
                "VALUES (?,?,?,?,?,1) ON CONFLICT(addr, node_id) DO UPDATE SET last_rssi=excluded.last_rssi, "
                "rssi_avg=round(coalesce(rssi_avg, excluded.rssi_avg)*0.8 + excluded.rssi_avg*0.2, 2), "
                "last_seen=max(coalesce(last_seen,0), excluded.last_seen), total=total+1",
                (addr, node, rssi, rssi, ts))
            self.stats["samples"] += 1
            if prof and prof.positioning:
                self.conn.execute("INSERT INTO sightings_raw(ts, node_id, addr, rssi) VALUES (?,?,?,?)",
                                  (ts, node, addr, rssi))
                self.stats["sightings"] += 1
            if prof and prof.sensor and decoded:
                self._sensor_frame(addr, node, rssi, ts, decoded)

    # ---- sensors -----------------------------------------------------------------------

    def _sensor_frame(self, addr: str, node: str, rssi: int, ts: int, dec: dict) -> None:
        if dec.get("encrypted") or "object" not in dec:
            return
        key = (addr, dec.get("counter"), dec["object"])
        seen = self._sensor_seen.get(key)
        if seen and ts - seen[2] < SENSOR_DEDUP_S * 1000:
            row, best, first_ts = seen
            if rssi > best:
                self.conn.execute("UPDATE sensor_readings SET rssi_best=?, node_best=?, nodes=nodes+1 WHERE id=?",
                                  (rssi, node, row))
                self._sensor_seen[key] = (row, rssi, first_ts)
            else:
                self.conn.execute("UPDATE sensor_readings SET nodes=nodes+1 WHERE id=?", (row,))
            self.stats["sensor_dupes"] += 1
            return
        cur = self.conn.execute(
            "INSERT INTO sensor_readings(ts, addr, counter, object, temp_c, humidity_pct, battery_pct, rssi_best, "
            "node_best) VALUES (?,?,?,?,?,?,?,?,?)",
            (ts, addr, dec.get("counter"), dec["object"], dec.get("temp_c"), dec.get("humidity_pct"),
             dec.get("battery_pct"), rssi, node))
        self._sensor_seen[key] = (cur.lastrowid, rssi, ts)
        self.conn.execute(
            "INSERT INTO sensors(addr, model, temp_c, humidity_pct, battery_pct, last_seen, rssi_best, node_best) "
            "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(addr) DO UPDATE SET model=coalesce(excluded.model, model), "
            "temp_c=coalesce(excluded.temp_c, temp_c), humidity_pct=coalesce(excluded.humidity_pct, humidity_pct), "
            "battery_pct=coalesce(excluded.battery_pct, battery_pct), last_seen=excluded.last_seen, "
            "rssi_best=excluded.rssi_best, node_best=excluded.node_best",
            (addr, dec.get("model"), dec.get("temp_c"), dec.get("humidity_pct"), dec.get("battery_pct"), ts,
             rssi, node))
        self.stats["sensor_readings"] += 1

    def prune(self, now: int | None = None) -> None:
        now = now or now_ms()
        cutoff = now - SENSOR_DEDUP_S * 1000
        self._sensor_seen = {k: v for k, v in self._sensor_seen.items() if v[2] >= cutoff}

    # ---- census ------------------------------------------------------------------------

    def _census(self, node: str, d: dict, now: int) -> None:
        t = int(d.get("t") or 0) or now
        window = max(1, int(d.get("window_s") or 15))
        for e in d.get("d", []):
            addr = str(e["a"]).upper()
            ts = t - int(e.get("age", 0))
            if "p" in e:
                self._update_payload(addr, e.get("t"), e["p"], e.get("h"), ts)
            elif addr not in self._has_payload:
                self._resync(node)
            self._seen(addr, ts, e.get("t"), e.get("name"))
            n = int(e.get("n", 0))
            tracked = bool(e.get("trk"))
            # Tracked devices already count/average per sample from the track tier.
            self.conn.execute(
                "INSERT INTO ble_device_nodes(addr, node_id, last_rssi, rssi_avg, rssi_min, rssi_max, rate_per_min, "
                "last_seen, total) VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(addr, node_id) DO UPDATE SET "
                "last_rssi=excluded.last_rssi, rssi_min=excluded.rssi_min, rssi_max=excluded.rssi_max, "
                "rate_per_min=excluded.rate_per_min, last_seen=max(coalesce(last_seen,0), excluded.last_seen), "
                "rssi_avg=CASE WHEN ? THEN rssi_avg ELSE round(coalesce(rssi_avg, excluded.rssi_avg)*0.7 + "
                "excluded.rssi_avg*0.3, 2) END, total=total + excluded.total",
                (addr, node, e.get("r"), e.get("r"), e.get("rmin"), e.get("rmax"), round(n * 60 / window, 1), ts,
                 0 if tracked else n, tracked))
        self.stats["census_devices"] += len(d.get("d", []))

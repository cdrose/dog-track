import json

from dogtrack import db, maintenance
from dogtrack.ingest import Ingest

from test_profiles import COLLAR, MIBEACON_AD

T0 = 1_796_200_000_000
COLLAR_MAC = "C0:FF:EE:00:00:01"
SENSOR_MAC = "58:2D:34:00:00:01"


class FakePusher:
    def __init__(self):
        self.desired = {"version": 42}
        self.pushed = []
        self.resyncs = []

    def resync(self, node):
        self.resyncs.append(node)
        return True

    def check(self, node, ver):
        if ver != 42:
            self.pushed.append(node)
            return True
        return False


def mk():
    conn = db.connect(":memory:")
    return conn, Ingest(conn, FakePusher())


def send(ing, node, kind, d, retained=False, now=T0):
    ing.handle(f"blegw/v1/{node}/{kind}", json.dumps(d).encode(), retained, now)


def test_status_registers_node_and_pushes_config():
    conn, ing = mk()
    send(ing, "blegw-aa", "status", {"state": "online", "fw": "0.2.0", "ip": "192.168.1.50", "cfg": 1})
    n = conn.execute("SELECT * FROM nodes").fetchone()
    assert n["fw"] == "0.2.0" and n["state"] == "online" and n["cfg_version"] == 1
    assert ing.pusher.pushed == ["blegw-aa"]
    kinds = [r["kind"] for r in conn.execute("SELECT kind FROM events ORDER BY id")]
    assert kinds == ["node_online", "config_pushed"]


def test_retained_offline_at_startup_is_not_an_event():
    conn, ing = mk()
    send(ing, "blegw-aa", "status", {"state": "offline"}, retained=True)
    assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 0
    send(ing, "blegw-aa", "status", {"state": "online", "cfg": 42})
    assert [r["kind"] for r in conn.execute("SELECT kind FROM events")] == ["node_online"]


def test_collar_samples_become_sightings_with_seq_gap_tracking():
    conn, ing = mk()
    send(ing, "blegw-aa", "adv", {"seq": 1, "t0": T0, "synced": True, "s": [
        {"a": COLLAR_MAC, "r": -70, "dt": 0, "t": "random", "h": "1", "p": COLLAR},
        {"a": COLLAR_MAC, "r": -72, "dt": 1652}]})
    send(ing, "blegw-aa", "adv", {"seq": 4, "t0": T0 + 5000, "synced": True, "s": [
        {"a": COLLAR_MAC, "r": -75, "dt": 0}]})
    dev = conn.execute("SELECT * FROM ble_devices").fetchone()
    assert dev["profile"] == "tractive_dog6" and dev["name"] == "TESTTRK1" and dev["addr_type"] == "random"
    ts = [r["ts"] for r in conn.execute("SELECT ts FROM sightings_raw ORDER BY ts")]
    assert ts == [T0, T0 + 1652, T0 + 5000]
    node = conn.execute("SELECT * FROM nodes").fetchone()
    assert node["adv_lost"] == 2 and node["samples"] == 3
    dn = conn.execute("SELECT * FROM ble_device_nodes").fetchone()
    assert dn["total"] == 3 and dn["last_rssi"] == -75


def test_sensor_frame_deduplicated_across_nodes_keeps_best_rssi():
    conn, ing = mk()
    for node, rssi in (("blegw-aa", -85), ("blegw-bb", -60), ("blegw-cc", -90)):
        send(ing, node, "adv", {"seq": 1, "t0": T0, "synced": True, "s": [
            {"a": SENSOR_MAC, "r": rssi, "dt": 0, "t": "public", "h": "2", "p": MIBEACON_AD}]})
    r = [dict(x) for x in conn.execute("SELECT * FROM sensor_readings")]
    assert len(r) == 1
    assert r[0]["temp_c"] == 17.8 and r[0]["rssi_best"] == -60 and r[0]["node_best"] == "blegw-bb"
    assert r[0]["nodes"] == 3
    s = conn.execute("SELECT * FROM sensors").fetchone()
    assert s["model"] == "LYWSDCGQ" and s["humidity_pct"] == 52.3
    # nothing positional is recorded for sensors
    assert conn.execute("SELECT count(*) FROM sightings_raw").fetchone()[0] == 0


def test_census_updates_registry_without_double_counting_tracked():
    conn, ing = mk()
    send(ing, "blegw-aa", "census", {"t": T0, "window_s": 15, "part": 1, "parts": 1, "d": [
        {"a": "11:22:33:44:55:66", "t": "random", "n": 30, "r": -60, "rmin": -65, "rmax": -55, "age": 100},
        {"a": COLLAR_MAC, "t": "random", "n": 9, "r": -80, "rmin": -88, "rmax": -75, "age": 200, "trk": True,
         "name": "TESTTRK1", "h": "1", "p": COLLAR}]})
    other = conn.execute("SELECT * FROM ble_device_nodes WHERE addr='11:22:33:44:55:66'").fetchone()
    assert other["rate_per_min"] == 120.0 and other["total"] == 30 and other["last_seen"] == T0 - 100
    collar = conn.execute("SELECT * FROM ble_device_nodes WHERE addr=?", (COLLAR_MAC,)).fetchone()
    assert collar["total"] == 0 and collar["rate_per_min"] == 36.0     # counted by the track tier instead


def test_stale_node_and_recovery():
    conn, ing = mk()
    send(ing, "blegw-aa", "status", {"state": "online", "cfg": 42})
    ing.check_stale(T0 + 121_000)
    assert conn.execute("SELECT state FROM nodes").fetchone()[0] == "stale"
    send(ing, "blegw-aa", "telemetry", {"uptime_s": 5}, now=T0 + 130_000)
    assert conn.execute("SELECT state FROM nodes").fetchone()[0] == "online"
    kinds = [r["kind"] for r in conn.execute("SELECT kind FROM events ORDER BY id")]
    assert kinds[-2:] == ["node_silent", "node_recovered"]


def test_downsample_minutes():
    conn, ing = mk()
    for i, temp in enumerate((20.0, 21.0, 22.0)):
        conn.execute("INSERT INTO sensor_readings(ts, addr, temp_c, humidity_pct) VALUES (?,?,?,?)",
                     (T0 - T0 % 60000 + i * 1000, SENSOR_MAC, temp, 50.0))
    n = maintenance.downsample(conn, T0 - T0 % 60000 + 61_000)
    row = conn.execute("SELECT * FROM sensor_readings_1m").fetchone()
    assert n == 1 and row["n"] == 3 and row["temp_mean"] == 21.0 and row["temp_max"] == 22.0


def test_garbage_is_counted_not_fatal():
    conn, ing = mk()
    ing.handle("blegw/v1/blegw-aa/adv", b"{not json", False, T0)
    ing.handle("blegw/v1/blegw-aa/adv", json.dumps({"no_seq": 1}).encode(), False, T0)
    ing.handle("other/topic", b"{}", False, T0)
    assert ing.stats["bad_json"] == 1 and ing.stats["bad_message"] == 1 and ing.stats["ignored_topic"] == 1


def test_resync_requested_when_payload_unknown():
    # Nodes send payloads only on change, so a fresh server must ask for them (static collar advert).
    conn, ing = mk()
    send(ing, "blegw-aa", "status", {"state": "online", "cfg": 42}, retained=True)
    assert ing.pusher.resyncs == ["blegw-aa"]                 # first message from the node
    send(ing, "blegw-aa", "adv", {"seq": 1, "t0": T0, "synced": True, "s": [{"a": COLLAR_MAC, "r": -70, "dt": 0}]})
    assert ing.pusher.resyncs == ["blegw-aa", "blegw-aa"]     # sample for a device with no payload yet
    assert conn.execute("SELECT count(*) FROM sightings_raw").fetchone()[0] == 0
    send(ing, "blegw-aa", "adv", {"seq": 2, "t0": T0 + 300, "synced": True, "s": [
        {"a": COLLAR_MAC, "r": -71, "dt": 0, "t": "random", "h": "1", "p": COLLAR},
        {"a": COLLAR_MAC, "r": -72, "dt": 1652}]})
    assert len(ing.pusher.resyncs) == 2                       # payload known now: no more requests
    assert conn.execute("SELECT count(*) FROM sightings_raw").fetchone()[0] == 2


def test_node_resync_command_is_rate_limited():
    from dogtrack.nodeconfig import NodeConfigPusher
    sent = []
    p = NodeConfigPusher(lambda t, payload, retain, qos: sent.append((t, json.loads(payload), retain)))
    assert p.resync("blegw-aa") and not p.resync("blegw-aa") and p.resync("blegw-bb")
    assert [(t, d["op"], r) for t, d, r in sent] == [("blegw/v1/blegw-aa/cmd", "resync", False),
                                                      ("blegw/v1/blegw-bb/cmd", "resync", False)]


# ---- solar/battery nodes (fw 0.5 power.c) ------------------------------------------------------------

class FakePublish:
    def __init__(self):
        self.sent = []

    def __call__(self, topic, payload, retain=False, qos=1):
        self.sent.append((topic, json.loads(payload)))
        return True


def mk_power():
    conn = db.connect(":memory:")
    pub = FakePublish()
    return conn, Ingest(conn, FakePusher(), pub), pub


def node_row(conn, node="blegw-aa"):
    return conn.execute("SELECT * FROM nodes WHERE id=?", (node,)).fetchone()


SLEEP = {"state": "sleeping", "mode": "night", "until": 0, "sleep_s": 860, "batt_v": 3.91, "panel_v": 0.4, "wakes": 3}


def test_sleep_and_wake_are_quiet_and_mode_changes_are_logged():
    conn, ing, _ = mk_power()
    send(ing, "blegw-aa", "status", {"state": "online", "cfg": 42})
    send(ing, "blegw-aa", "telemetry", {"power": {"mode": "full", "batt_v": 4.0, "panel_v": 5.1}}, now=T0 + 1000)
    send(ing, "blegw-aa", "status", SLEEP, now=T0 + 2000)
    r = node_row(conn)
    assert r["state"] == "sleeping" and r["sleep_until"] == T0 + 2000 + 860_000 and r["power_mode"] == "night"
    assert json.loads(r["power"])["asleep"] is True
    ing.check_stale(T0 + 800_000)                    # asleep, nothing to say even after the 2 min stale time
    assert node_row(conn)["state"] == "sleeping"
    send(ing, "blegw-aa", "status", {"state": "online", "cfg": 42}, now=T0 + 863_000)
    assert node_row(conn)["state"] == "online"
    ev = [(e["kind"], json.loads(e["payload"]) if e["payload"] else None)
          for e in conn.execute("SELECT kind, payload FROM events ORDER BY id")]
    # first sight of the node, then only the mode change: no node_offline / node_online for a routine sleep
    assert [k for k, _ in ev] == ["node_online", "power_mode"]
    assert ev[1][1]["from"] == "full" and ev[1][1]["to"] == "night"


def test_messages_trailing_the_sleep_notice_dont_wake_the_node():
    # Telemetry sent just before deep sleep can arrive after the sleep notice. It must not flip the node back
    # to online (it would go stale two minutes later and raise a false "offline" alert).
    conn, ing, _ = mk_power()
    send(ing, "blegw-aa", "status", {"state": "online", "cfg": 42})
    send(ing, "blegw-aa", "status", dict(SLEEP, mode="survival", sleep_s=3560), now=T0 + 1000)
    send(ing, "blegw-aa", "telemetry", {"power": {"mode": "survival", "batt_v": 3.93}}, now=T0 + 1100)
    send(ing, "blegw-aa", "adv", {"seq": 1, "t0": T0, "synced": True, "s": []}, now=T0 + 1200)
    assert node_row(conn)["state"] == "sleeping"
    assert json.loads(node_row(conn)["power"])["asleep"] is True
    ing.check_stale(T0 + 200_000)
    assert node_row(conn)["state"] == "sleeping"
    assert not conn.execute("SELECT 1 FROM events WHERE kind IN ('node_silent','node_offline')").fetchone()
    # the real wake an hour later still counts
    send(ing, "blegw-aa", "telemetry", {"power": {"mode": "survival", "batt_v": 3.95}}, now=T0 + 3_561_000)
    assert node_row(conn)["state"] == "online"


def test_missed_wake_goes_stale_after_grace_then_recovers():
    conn, ing, _ = mk_power()
    send(ing, "blegw-aa", "status", {"state": "online", "cfg": 42})
    send(ing, "blegw-aa", "status", SLEEP, now=T0)
    due = T0 + 860_000
    ing.check_stale(due + 120_000 + 85_000)          # within 2 min + 10 % of the sleep
    assert node_row(conn)["state"] == "sleeping"
    ing.check_stale(due + 120_000 + 87_000)
    r = node_row(conn)
    assert r["state"] == "stale" and json.loads(r["power"])["missed_wake"] == 1
    assert conn.execute("SELECT kind FROM events ORDER BY id DESC").fetchone()[0] == "node_missed_wake"
    send(ing, "blegw-aa", "telemetry", {"power": {"mode": "night", "batt_v": 3.8}}, now=due + 400_000)
    r = node_row(conn)
    assert r["state"] == "online" and "missed_wake" not in json.loads(r["power"])


def test_retained_sleep_at_server_start_uses_the_nodes_wake_time():
    conn, ing, _ = mk_power()
    send(ing, "blegw-aa", "status", dict(SLEEP, until=T0 + 300_000), retained=True, now=T0)
    r = node_row(conn)
    assert r["state"] == "sleeping" and r["sleep_until"] == T0 + 300_000
    assert conn.execute("SELECT count(*) FROM events").fetchone()[0] == 0


def test_stay_awake_is_queued_while_asleep_and_sent_on_wake():
    conn, ing, pub = mk_power()
    send(ing, "blegw-aa", "status", {"state": "online", "cfg": 42})
    send(ing, "blegw-aa", "status", SLEEP, now=T0 + 1000)
    r = ing.request_stay_awake("blegw-aa", 60, T0 + 5000)
    assert r == {"node_id": "blegw-aa", "minutes": 60, "sent": False, "queued": True} and pub.sent == []
    send(ing, "blegw-aa", "status", {"state": "online", "cfg": 42}, now=T0 + 900_000)
    assert pub.sent == [("blegw/v1/blegw-aa/cmd", {"id": f"stay-{T0 + 5000}", "op": "stay_awake", "args": {"minutes": 60}})]
    # a result for some other request doesn't clear it; the matching one does
    send(ing, "blegw-aa", "cmd/result", {"id": "stay-1", "ok": True}, now=T0 + 901_000)
    assert node_row(conn)["stay_awake_min"] == 60
    send(ing, "blegw-aa", "cmd/result", {"id": f"stay-{T0 + 5000}", "ok": True, "granted_s": 3600}, now=T0 + 901_000)
    assert node_row(conn)["stay_awake_min"] is None
    assert conn.execute("SELECT kind FROM events ORDER BY id DESC").fetchone()[0] == "stay_awake"
    send(ing, "blegw-aa", "status", {"state": "online", "cfg": 42}, now=T0 + 950_000)
    assert len(pub.sent) == 1                        # not sent again


def test_stay_awake_on_an_online_node_is_sent_now_and_cancel_while_asleep_just_drops_it():
    conn, ing, pub = mk_power()
    send(ing, "blegw-aa", "status", {"state": "online", "cfg": 42})
    assert ing.request_stay_awake("blegw-aa", 9999, T0)["sent"] is True
    assert pub.sent[-1][1]["args"] == {"minutes": 720}
    send(ing, "blegw-aa", "status", SLEEP, now=T0 + 1000)
    ing.request_stay_awake("blegw-aa", 30, T0 + 2000)
    assert ing.request_stay_awake("blegw-aa", 0, T0 + 3000) == {"node_id": "blegw-aa", "minutes": 0, "sent": False,
                                                                 "queued": False}
    assert node_row(conn)["stay_awake_min"] is None and len(pub.sent) == 1


# ---- restarts, malformed input, retention -------------------------------------------------------------

def test_node_recorded_online_goes_stale_after_a_restart_and_is_resynced():
    conn, ing = mk()
    send(ing, "blegw-aa", "status", {"state": "online", "cfg": 42})
    ing.flush()
    restarted = Ingest(conn, FakePusher())                 # a new server process on the same database
    restarted.check_stale(T0 + 121_000)
    assert node_row(conn)["state"] == "stale"
    send(restarted, "blegw-aa", "telemetry", {"uptime_s": 9}, now=T0 + 130_000)
    assert node_row(conn)["state"] == "online"
    assert restarted.pusher.resyncs == ["blegw-aa"]        # still asked for payloads on its first message


def test_json_that_is_not_an_object_is_a_bad_message():
    conn, ing = mk()
    for body in (b"[1, 2]", b"42", b'"x"', b"null"):
        ing.handle("blegw/v1/blegw-aa/status", body, False, T0)
    assert ing.stats["bad_message"] == 4 and not conn.execute("SELECT 1 FROM nodes").fetchone()


def test_addresses_are_stored_upper_case():
    conn, ing = mk()
    lower = COLLAR_MAC.lower()
    send(ing, "blegw-aa", "adv", {"seq": 1, "t0": T0, "synced": True, "s": [
        {"a": lower, "r": -70, "dt": 0, "t": "random", "h": "1", "p": COLLAR}]})
    send(ing, "blegw-aa", "census", {"t": T0, "window_s": 15, "d": [
        {"a": lower, "t": "random", "n": 3, "r": -70, "rmin": -72, "rmax": -68, "age": 0, "trk": True},
        {"a": "aa:bb:cc:dd:ee:ff", "n": 1, "r": -90, "rmin": -90, "rmax": -90, "age": 0}]})
    assert {r["addr"] for r in conn.execute("SELECT addr FROM ble_devices")} == {COLLAR_MAC, "AA:BB:CC:DD:EE:FF"}
    assert {r["addr"] for r in conn.execute("SELECT addr FROM sightings_raw")} == {COLLAR_MAC}
    got = []
    ing.on_gatt = lambda node, d, now: got.append(d)
    send(ing, "blegw-aa", "gatt/evt", {"session": "s1", "addr": lower, "ok": True})
    assert got[0]["addr"] == COLLAR_MAC


def test_retention_forgets_old_devices_but_keeps_dogs_and_sensors():
    conn, ing = mk()
    day = maintenance.DAY
    for addr in ("11:11:11:11:11:11", "22:22:22:22:22:22", COLLAR_MAC, SENSOR_MAC):
        send(ing, "blegw-aa", "census", {"t": T0, "window_s": 15, "d": [
            {"a": addr, "n": 1, "r": -80, "rmin": -80, "rmax": -80, "age": 0, "h": "1", "p": COLLAR}]})
    conn.execute("INSERT INTO dogs(addr, name) VALUES (?, 'Biscuit')", (COLLAR_MAC,))
    conn.execute("INSERT INTO sensors(addr, last_seen) VALUES (?, ?)", (SENSOR_MAC, T0))
    conn.execute("UPDATE ble_devices SET last_seen=? WHERE addr='22:22:22:22:22:22'", (T0 + 10 * day,))
    forgotten = []
    out = maintenance.retention(conn, T0 + 15 * day, 7, device_days=14, forget=forgotten.extend)
    assert out["ble_devices"] == 1 and forgotten == ["11:11:11:11:11:11"]
    left = {r["addr"] for r in conn.execute("SELECT addr FROM ble_devices")}
    assert left == {"22:22:22:22:22:22", COLLAR_MAC, SENSOR_MAC}
    assert not conn.execute("SELECT 1 FROM ble_device_nodes WHERE addr='11:11:11:11:11:11'").fetchone()
    ing.forget_devices(forgotten)
    assert "11:11:11:11:11:11" not in ing._profile and "11:11:11:11:11:11" not in ing._has_payload
    assert COLLAR_MAC in ing._has_payload

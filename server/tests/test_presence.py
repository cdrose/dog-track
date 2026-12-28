"""Presence watch and alerts (presence.py, notify.py, the /alerts and walk endpoints)."""
import json

import pytest

from dogtrack import alerts, db, notify, presence

BISCUIT, PEPPER = "C0:FF:EE:00:00:01", "C0:FF:EE:00:00:02"
T0 = 1_800_000_000_000
MIN = 60_000


class Yard:
    """A database with two gateways and two named dogs; `hear()` plays what ingest would write."""

    def __init__(self):
        self.conn = db.connect(":memory:")
        for nid in ("blegw-aa", "blegw-bb"):
            self.conn.execute("INSERT INTO nodes(id, state, first_seen, last_seen, state_since) VALUES (?,?,?,?,?)",
                              (nid, "online", T0, T0, T0))
        for addr, name in ((BISCUIT, "Biscuit"), (PEPPER, "Pepper")):
            self.conn.execute("INSERT INTO ble_devices(addr, profile, first_seen, last_seen) VALUES (?,?,?,?)",
                              (addr, "tractive_dog6", T0, T0))
            self.conn.execute("INSERT INTO dogs(addr, name) VALUES (?,?)", (addr, name))
        self.watch = presence.Watch(self.conn, T0)

    def gateways_report(self, t):
        self.conn.execute("UPDATE nodes SET last_seen=? WHERE state='online'", (t,))

    def hear(self, addr, t, n=4, node="blegw-aa", rssi=-70):
        for i in range(n):
            ts = t - (n - 1 - i) * 600
            self.conn.execute("INSERT INTO sightings_raw(ts, node_id, addr, rssi) VALUES (?,?,?,?)", (ts, node, addr, rssi))
            self.conn.execute("UPDATE ble_devices SET last_seen=max(last_seen, ?) WHERE addr=?", (ts, addr))
            self.conn.execute("INSERT INTO ble_device_nodes(addr, node_id, last_rssi, rssi_avg, last_seen, total) "
                              "VALUES (?,?,?,?,?,1) ON CONFLICT(addr, node_id) DO UPDATE SET last_rssi=excluded.last_rssi, "
                              "last_seen=excluded.last_seen", (addr, node, rssi, rssi, ts))

    def run(self, start, end, heard=(), step=5000):
        """Tick every 5 s from start to end; dogs in `heard` are heard every tick. Returns all alerts."""
        out = []
        for t in range(start, end + 1, step):
            self.gateways_report(t)
            for a in heard:
                self.hear(a, t, n=2)
            out += self.watch.tick(t)
        return out


def titles(alerts):
    return [a.title for a in alerts]


def test_dog_unheard_for_5_min_alerts_once_then_reminds_then_back():
    y = Yard()
    assert y.run(T0, T0 + 4 * MIN, heard=[BISCUIT, PEPPER]) == []
    last = T0 + 4 * MIN
    # Pepper goes quiet; Biscuit stays
    a = y.run(last + 5000, last + 5 * MIN - 5000, heard=[BISCUIT])
    assert a == []
    a = y.run(last + 5 * MIN, last + 5 * MIN, heard=[BISCUIT])
    assert titles(a) == ["Pepper may have left the yard"] and a[0].priority == alerts.URGENT
    assert "blegw-aa" in a[0].message and "Gateways online: 2 of 2" in a[0].message
    # no repeat until the reminder time, then at most max_reminders (2)
    a = y.run(last + 5 * MIN + 5000, last + 5 * MIN + 60 * MIN, heard=[BISCUIT])
    assert titles(a) == ["Pepper still not heard", "Pepper still not heard"]
    # one stray packet isn't "back"; three in 30 s are
    t = last + 70 * MIN
    y.run(last + 65 * MIN + 5000, t - 5000, heard=[BISCUIT])
    y.hear(BISCUIT, t)
    y.hear(PEPPER, t, n=1)
    y.gateways_report(t)
    assert y.watch.tick(t) == []
    y.hear(PEPPER, t + 5000, n=3)
    y.hear(BISCUIT, t + 5000)
    y.gateways_report(t + 5000)
    a = y.watch.tick(t + 5000)
    assert titles(a) == ["Pepper is back"] and "after 1 h 10 min" in a[0].message
    assert presence.presence_of(y.conn, PEPPER)["state"] == "home"
    ev = [json.loads(r["payload"])["title"] for r in y.conn.execute("SELECT payload FROM events WHERE kind='alert' ORDER BY id")]
    assert ev == ["Pepper may have left the yard", "Pepper still not heard", "Pepper still not heard", "Pepper is back"]


def test_blind_time_does_not_count_and_raises_one_system_alert():
    y = Yard()
    y.run(T0, T0 + MIN, heard=[BISCUIT, PEPPER])
    # every gateway stops reporting (broker down) for 10 minutes: no dog alerts, one system alert
    out = []
    for t in range(T0 + MIN + 5000, T0 + 11 * MIN, 5000):
        out += y.watch.tick(t)
    assert titles(out) == ["Can't watch the dogs"]
    # reporting again but neither dog heard yet: the 5 minutes count from now, not from the last sighting
    t = T0 + 11 * MIN
    a = y.run(t, t + 4 * MIN)
    assert titles(a) == ["Watching the dogs again"]
    a = y.run(t + 4 * MIN + 5000, t + 5 * MIN)
    assert sorted(titles(a)) == ["Biscuit may have left the yard", "Pepper may have left the yard"]


def test_server_start_counts_from_start_not_from_old_sightings():
    y = Yard()
    y.conn.execute("UPDATE ble_devices SET last_seen=?", (T0 - 60 * MIN,))      # heard an hour before start
    assert y.run(T0, T0 + 4 * MIN) == []                                        # not straight away
    assert len(y.run(T0 + 5 * MIN, T0 + 5 * MIN)) == 2


def test_offline_gateway_alerts_after_2_min_and_when_back():
    y = Yard()
    y.run(T0, T0 + MIN, heard=[BISCUIT, PEPPER])
    y.conn.execute("UPDATE nodes SET state='offline', state_since=? WHERE id='blegw-bb'", (T0 + MIN,))
    a = y.run(T0 + MIN + 5000, T0 + 4 * MIN, heard=[BISCUIT, PEPPER])
    assert titles(a) == ["Gateway blegw-bb is offline"]
    y.conn.execute("UPDATE nodes SET state='online', state_since=? WHERE id='blegw-bb'", (T0 + 5 * MIN,))
    a = y.run(T0 + 5 * MIN, T0 + 5 * MIN, heard=[BISCUIT, PEPPER])
    assert titles(a) == ["Gateway blegw-bb is back"] and a[0].priority == alerts.LOW


def test_walk_mutes_alerts_and_ends_when_the_dog_is_back():
    y = Yard()
    y.run(T0, T0 + MIN, heard=[BISCUIT, PEPPER])
    presence.start_walk(y.conn, BISCUIT, T0 + MIN, 120)
    assert y.run(T0 + MIN + 5000, T0 + 60 * MIN, heard=[PEPPER]) == []          # out for an hour: quiet
    t = T0 + 61 * MIN
    y.hear(BISCUIT, t)
    y.gateways_report(t)
    a = y.watch.tick(t)
    assert titles(a) == ["Biscuit is back from the walk"]
    assert presence.presence_of(y.conn, BISCUIT)["state"] == "home"
    # and alerts are on again
    a = y.run(t + 5000, t + 5 * MIN + 5000, heard=[PEPPER])
    assert titles(a) == ["Biscuit may have left the yard"]


def test_walk_time_running_out_while_still_away_alerts():
    y = Yard()
    y.run(T0, T0 + MIN, heard=[BISCUIT, PEPPER])
    presence.start_walk(y.conn, BISCUIT, T0 + MIN, 30)
    a = y.run(T0 + MIN + 5000, T0 + 32 * MIN, heard=[PEPPER])
    assert titles(a) == ["Biscuit isn't back from the walk"]
    assert presence.presence_of(y.conn, BISCUIT)["state"] == "missing"


def test_walk_that_never_left_just_ends():
    y = Yard()
    presence.start_walk(y.conn, BISCUIT, T0, 10)
    assert y.run(T0, T0 + 15 * MIN, heard=[BISCUIT, PEPPER]) == []
    assert presence.presence_of(y.conn, BISCUIT)["state"] == "home"


def test_away_mutes_for_days_until_the_dog_is_home():
    y = Yard()
    y.run(T0, T0 + MIN, heard=[BISCUIT, PEPPER])
    presence.start_walk(y.conn, BISCUIT, T0 + MIN, 120)
    y.run(T0 + MIN + 5000, T0 + 20 * MIN, heard=[PEPPER])
    presence.start_walk(y.conn, BISCUIT, T0 + 20 * MIN, None)                   # already out: walk -> away
    t = T0 + 4 * 24 * 60 * MIN
    assert y.run(T0 + 20 * MIN + 5000, t, heard=[PEPPER], step=60_000) == []    # four days, not a word
    assert presence.presence_of(y.conn, BISCUIT)["walk_until"] is None
    y.watch = presence.Watch(y.conn, t)                                         # a server restart changes nothing
    assert y.run(t, t + 30 * MIN, heard=[PEPPER]) == []
    t += 31 * MIN
    y.hear(BISCUIT, t)
    y.gateways_report(t)
    assert titles(y.watch.tick(t)) == ["Biscuit is home again"]
    assert titles(y.run(t + 5000, t + 5 * MIN + 5000, heard=[PEPPER])) == ["Biscuit may have left the yard"]


def test_away_while_missing_stops_the_reminders():
    y = Yard()
    a = y.run(T0, T0 + 6 * MIN, heard=[PEPPER])
    assert titles(a) == ["Biscuit may have left the yard"]
    presence.start_walk(y.conn, BISCUIT, T0 + 6 * MIN, None)
    assert y.run(T0 + 6 * MIN + 5000, T0 + 120 * MIN, heard=[PEPPER]) == []


def test_away_dog_that_never_leaves_is_watched_again():
    y = Yard()
    presence.start_walk(y.conn, BISCUIT, T0, None)
    day = presence.AWAY_LEAVE_MS
    assert y.run(T0, T0 + day - MIN, heard=[BISCUIT, PEPPER], step=20_000) == []
    assert titles(y.run(T0 + day, T0 + day + MIN, heard=[BISCUIT, PEPPER])) == ["Biscuit is still at home"]
    assert presence.presence_of(y.conn, BISCUIT)["state"] == "home"


def test_unnamed_collar_is_not_watched():
    y = Yard()
    y.conn.execute("DELETE FROM dogs WHERE addr=?", (PEPPER,))
    a = y.run(T0, T0 + 6 * MIN, heard=[BISCUIT])
    assert a == []


# ---- delivery and API ---------------------------------------------------------------------------

def test_alerts_config_token_is_write_only(client, monkeypatch):
    r = client.get("/api/v1/alerts").json()
    assert r["config"]["enabled"] is False and r["config"]["absent_after_s"] == 300
    assert client.put("/api/v1/alerts", json={"enabled": True}).status_code == 422          # no topic yet
    r = client.put("/api/v1/alerts", json={"topic": "dogtrack-abc123", "token": "tk_secret", "enabled": True,
                                           "absent_after_s": 600}).json()
    assert r["config"]["topic"] == "dogtrack-abc123" and r["config"]["has_token"] is True
    assert "tk_secret" not in json.dumps(client.get("/api/v1/alerts").json())
    assert client.put("/api/v1/alerts", json={"topic": "has spaces"}).status_code == 422
    assert client.put("/api/v1/alerts", json={"ntfy_url": "ftp://x"}).status_code == 422
    assert client.put("/api/v1/alerts", json={"absent_after_s": 5}).status_code == 422
    r = client.put("/api/v1/alerts", json={"token": ""}).json()
    assert r["config"]["has_token"] is False and r["config"]["absent_after_s"] == 600

    sent = []
    monkeypatch.setattr(notify, "_post", lambda url, token, body: sent.append((url, token, body)))
    client.put("/api/v1/alerts", json={"token": "tk_x", "click_url": "http://192.168.1.10:8090/"})
    assert client.post("/api/v1/alerts/test").json() == {"ok": True}
    url, token, body = sent[0]
    assert url == "https://ntfy.sh" and token == "tk_x"
    assert body["topic"] == "dogtrack-abc123" and body["priority"] == 3 and body["click"] == "http://192.168.1.10:8090/"

    def fail(*_):
        raise RuntimeError("can't reach https://ntfy.sh: timed out")
    monkeypatch.setattr(notify, "_post", fail)
    r = client.post("/api/v1/alerts/test")
    assert r.status_code == 502 and "timed out" in r.json()["detail"]


def test_walk_endpoints_and_presence_on_dogs(client):
    conn = client.app.state.conn
    conn.execute("INSERT INTO ble_devices(addr, profile, first_seen, last_seen) VALUES (?,?,?,?)",
                 (BISCUIT, "tractive_dog6", T0, T0))
    assert client.post(f"/api/v1/dogs/{BISCUIT}/walk", json={"minutes": 60}).status_code == 404   # not named
    client.put(f"/api/v1/dogs/{BISCUIT}", json={"name": "Biscuit"})
    r = client.post(f"/api/v1/dogs/{BISCUIT.lower()}/walk", json={"minutes": 60}).json()
    assert r["state"] == "walk" and r["walk_until"] > r["since"]
    d = client.get("/api/v1/dogs").json()[0]
    assert d["presence"]["state"] == "walk"
    assert client.delete(f"/api/v1/dogs/{BISCUIT}/walk").json()["state"] == "home"
    assert client.post(f"/api/v1/dogs/{BISCUIT}/walk", json={"minutes": 1}).status_code == 422
    r = client.post(f"/api/v1/dogs/{BISCUIT}/walk", json={"minutes": None}).json()                # away
    assert r["state"] == "walk" and r["walk_until"] is None
    assert client.post(f"/api/v1/dogs/{BISCUIT}/walk", json={}).json()["walk_until"] > r["since"]


@pytest.mark.anyio
async def test_dispatch_does_nothing_until_enabled(monkeypatch):
    conn = db.connect(":memory:")
    n = notify.Notifier(conn)
    sent = []
    monkeypatch.setattr(notify, "_post", lambda *a: sent.append(a))
    a = alerts.Alert("t", "m", 5)
    n.dispatch([a])
    presence.set_config(conn, {"topic": "x", "enabled": True})
    n.dispatch([a])
    for t in list(n._tasks):
        await t
    assert len(sent) == 1 and n.status()["sent"] == 1


# ---- solar/battery gateways (fw 0.5) -----------------------------------------------------------------

def test_sleeping_gateway_is_not_offline_but_a_missed_wake_alerts():
    y = Yard()
    y.conn.execute("UPDATE nodes SET state='sleeping', state_since=?, sleep_until=?, power=? WHERE id='blegw-bb'",
                   (T0, T0 + 15 * MIN, json.dumps({"mode": "night", "batt_v": 3.9, "sleep_s": 900})))
    out = []
    for t in range(T0, T0 + 10 * MIN, 5000):
        y.conn.execute("UPDATE nodes SET last_seen=? WHERE id='blegw-aa'", (t,))
        y.hear(BISCUIT, t, n=2)
        y.hear(PEPPER, t, n=2)
        out += y.watch.tick(t)
    assert out == []
    # it misses its wake: ingest marks it stale with missed_wake
    y.conn.execute("UPDATE nodes SET state='stale', state_since=?, power=? WHERE id='blegw-bb'",
                   (T0 + 20 * MIN, json.dumps({"mode": "night", "batt_v": 3.9, "missed_wake": 1})))
    y.conn.execute("UPDATE nodes SET last_seen=? WHERE id='blegw-aa'", (T0 + 22 * MIN,))
    y.hear(BISCUIT, T0 + 22 * MIN)
    y.hear(PEPPER, T0 + 22 * MIN)
    out = y.watch.tick(T0 + 22 * MIN)
    assert titles(out) == ["Gateway blegw-bb didn't wake up"]
    assert "3.90 V" in out[0].message and "back by" in out[0].message


def test_low_battery_alerts_once_and_recovers():
    y = Yard()
    y.gateways_report(T0)
    y.conn.execute("UPDATE nodes SET power_mode='survival', power=? WHERE id='blegw-bb'", (json.dumps({"batt_v": 3.41}),))
    out = y.watch.tick(T0) + y.watch.tick(T0 + 5000)
    assert titles(out) == ["Gateway blegw-bb: battery low"] and "3.41 V" in out[0].message
    y.conn.execute("UPDATE nodes SET power_mode='full', power=? WHERE id='blegw-bb'", (json.dumps({"batt_v": 3.74}),))
    assert titles(y.watch.tick(T0 + 10_000)) == ["Gateway blegw-bb: battery recovered"]


def test_gateways_line_counts_sleeping_nodes():
    y = Yard()
    y.conn.execute("UPDATE nodes SET state='sleeping' WHERE id='blegw-bb'")
    assert y.watch._gateways_line() == "Gateways online: 1 of 2, 1 asleep."


def test_stay_awake_endpoint(client):
    assert client.post("/api/v1/nodes/blegw-zz/stay-awake", json={"minutes": 30}).status_code == 404
    st = client.app.state
    st.conn.execute("INSERT INTO nodes(id, state, first_seen, last_seen, state_since) VALUES ('blegw-zz','sleeping',1,1,1)")
    st.ingest._node_state["blegw-zz"] = "sleeping"
    r = client.post("/api/v1/nodes/blegw-zz/stay-awake", json={"minutes": 45}).json()
    assert r == {"node_id": "blegw-zz", "minutes": 45, "sent": False, "queued": True}
    assert client.post("/api/v1/nodes/blegw-zz/stay-awake", json={"minutes": 721}).status_code == 422
    n = [x for x in client.get("/api/v1/nodes").json() if x["id"] == "blegw-zz"][0]
    assert n["stay_awake_min"] == 45 and n["state"] == "sleeping"


# ---- eco gateways (fw 0.6): check in every few minutes by day ---------------------------------------

def _eco_asleep(y, node, until, now):
    y.conn.execute("UPDATE nodes SET state='sleeping', state_since=?, sleep_until=?, power_mode='eco', power=? WHERE id=?",
                   (now, until, json.dumps({"mode": "eco", "sleep_s": 260, "asleep": True}), node))


def _tick_aa(y, start, end, heard=()):
    out = []
    for t in range(start, end + 1, 5000):
        y.conn.execute("UPDATE nodes SET last_seen=? WHERE id='blegw-aa'", (t,))
        for a in heard:
            y.hear(a, t, n=2)
        out += y.watch.tick(t)
    return out


def test_missing_alert_waits_for_a_sleeping_eco_gateway_that_heard_the_dog():
    y = Yard()
    y.hear(BISCUIT, T0, node="blegw-bb")              # Biscuit is by the eco gateway only
    _eco_asleep(y, "blegw-bb", T0 + 5 * MIN, T0 + 30_000)
    # 5 min unheard, but bb is asleep and due back: hold
    assert titles(_tick_aa(y, T0, T0 + 5 * MIN + 5000, heard=[PEPPER])) == []
    # bb wakes and hears Biscuit: no alert at all
    t = T0 + 5 * MIN + 10_000
    y.conn.execute("UPDATE nodes SET state='online', state_since=? WHERE id='blegw-bb'", (t,))
    y.hear(BISCUIT, t + 5000, node="blegw-bb")
    assert titles(_tick_aa(y, t, t + 2 * MIN, heard=[PEPPER])) == []
    assert presence.presence_of(y.conn, BISCUIT)["state"] == "home"


def test_missing_alert_fires_once_the_woken_eco_gateway_has_listened():
    y = Yard()
    y.hear(BISCUIT, T0, node="blegw-bb")
    _eco_asleep(y, "blegw-bb", T0 + 5 * MIN, T0 + 30_000)
    assert titles(_tick_aa(y, T0, T0 + 5 * MIN + 5000, heard=[PEPPER])) == []
    t = T0 + 5 * MIN + 10_000                       # bb wakes but doesn't hear Biscuit
    y.conn.execute("UPDATE nodes SET state='online', state_since=? WHERE id='blegw-bb'", (t,))
    assert titles(_tick_aa(y, t, t + 40_000, heard=[PEPPER])) == []       # still listening
    a = _tick_aa(y, t + 45_000, t + 60_000, heard=[PEPPER])
    assert titles(a) == ["Biscuit may have left the yard"] and "for 6 min" in a[0].message


def test_hold_waits_only_for_gateways_due_back_in_time_including_ones_that_never_heard_the_dog():
    y = Yard()
    y.hear(BISCUIT, T0, node="blegw-bb")
    _eco_asleep(y, "blegw-bb", T0 + 60 * MIN, T0 + 30_000)              # due back far too late: no hold
    a = _tick_aa(y, T0, T0 + 6 * MIN, heard=[PEPPER])
    assert titles(a) == ["Biscuit may have left the yard"] and "for 5 min" in a[0].message
    # A gateway that is asleep and hasn't heard the dog lately also holds the alert: the dog may have
    # wandered over to it. It wakes, hears the dog, and there's no alert.
    y2 = Yard()
    _eco_asleep(y2, "blegw-bb", T0 + 7 * MIN, T0)
    y2.conn.execute("UPDATE nodes SET last_seen=? WHERE id='blegw-bb'", (T0,))
    y2.hear(BISCUIT, T0, node="blegw-aa")
    assert titles(_tick_aa(y2, T0, T0 + 7 * MIN, heard=[PEPPER])) == []
    t = T0 + 7 * MIN + 5000
    y2.conn.execute("UPDATE nodes SET state='online', state_since=? WHERE id='blegw-bb'", (t,))
    y2.hear(BISCUIT, t + 10_000, node="blegw-bb")
    assert titles(_tick_aa(y2, t, t + 3 * MIN, heard=[PEPPER])) == []
    # ... and a gateway that oversleeps doesn't hold it for ever
    y3 = Yard()
    _eco_asleep(y3, "blegw-bb", T0 + 7 * MIN, T0)
    y3.hear(BISCUIT, T0, node="blegw-aa")
    a = _tick_aa(y3, T0, T0 + 12 * MIN, heard=[PEPPER])
    assert titles(a) == ["Biscuit may have left the yard"] and "for 10 min" in a[0].message


def test_each_sleeping_gateway_gets_one_check_in():
    # A gateway that keeps waking without hearing the dog must not renew the hold with every sleep:
    # it gets one check-in, then the alert goes out.
    y = Yard()
    y.hear(BISCUIT, T0, node="blegw-bb")
    _eco_asleep(y, "blegw-bb", T0 + 5 * MIN, T0 + 5000)
    y.conn.execute("UPDATE nodes SET last_seen=? WHERE id='blegw-bb'", (T0 + 5000,))
    assert titles(_tick_aa(y, T0, T0 + 5 * MIN + 5000, heard=[PEPPER])) == []
    t = T0 + 5 * MIN + 10_000                       # wakes, listens 35 s without hearing Biscuit, sleeps
    y.conn.execute("UPDATE nodes SET state='online', state_since=? WHERE id='blegw-bb'", (t,))
    assert titles(_tick_aa(y, t, t + 30_000, heard=[PEPPER])) == []
    y.conn.execute("UPDATE nodes SET last_seen=? WHERE id='blegw-bb'", (t + 35_000,))
    _eco_asleep(y, "blegw-bb", t + 35_000 + 260_000, t + 35_000)
    a = _tick_aa(y, t + 35_000, t + 45_000, heard=[PEPPER])
    assert titles(a) == ["Biscuit may have left the yard"] and "for 6 min" in a[0].message


def test_suspected_missing_keeps_sleepers_awake_and_stands_down_when_heard():
    y = Yard()
    calls = []
    y.watch.wake = lambda node, minutes: calls.append((node, minutes))
    y.hear(BISCUIT, T0, node="blegw-bb")
    _eco_asleep(y, "blegw-bb", T0 + 6 * MIN, T0 + 5000)
    assert titles(_tick_aa(y, T0, T0 + 5 * MIN + 5000, heard=[PEPPER])) == []
    assert calls == [("blegw-bb", presence.MISSING_WAKE_MIN)]         # asked once the hold began
    _tick_aa(y, T0 + 5 * MIN + 10_000, T0 + 5 * MIN + 30_000, heard=[PEPPER])
    assert len(calls) == 1                                             # ... and only once
    t = T0 + 6 * MIN + 10_000                       # bb wakes and hears Biscuit: no alert, gateways stand down
    y.conn.execute("UPDATE nodes SET state='online', state_since=? WHERE id='blegw-bb'", (t,))
    y.hear(BISCUIT, t + 5000, node="blegw-bb")
    assert titles(_tick_aa(y, t, t + MIN, heard=[PEPPER])) == []
    assert calls[-1] == ("blegw-bb", 0) and not y.watch.suspect


def test_missing_dog_keeps_eco_gateways_awake_until_it_is_back():
    y = Yard()
    calls = []
    y.watch.wake = lambda node, minutes: calls.append((node, minutes))
    y.conn.execute("UPDATE nodes SET power_mode='eco' WHERE id='blegw-bb'")
    y.hear(BISCUIT, T0, node="blegw-aa")
    _tick_aa(y, T0, T0 + 5 * MIN, heard=[PEPPER])
    assert calls == [("blegw-bb", presence.MISSING_WAKE_MIN)]
    t = T0 + 8 * MIN
    y.hear(BISCUIT, t, node="blegw-bb")
    y.conn.execute("UPDATE nodes SET last_seen=? WHERE id='blegw-aa'", (t,))
    assert titles(y.watch.tick(t)) == ["Biscuit is back"]
    assert calls[-1] == ("blegw-bb", 0)


def test_eco_counts_as_recovered_from_low_battery():
    y = Yard()
    y.gateways_report(T0)
    y.conn.execute("UPDATE nodes SET power_mode='survival', power=? WHERE id='blegw-bb'", (json.dumps({"batt_v": 3.41}),))
    y.watch.tick(T0)
    y.conn.execute("UPDATE nodes SET power_mode='eco', power=? WHERE id='blegw-bb'", (json.dumps({"batt_v": 4.01}),))
    assert titles(y.watch.tick(T0 + 5000)) == ["Gateway blegw-bb: battery recovered"]


def test_eco_gateway_with_a_lost_sleep_notice_is_not_offline_until_it_misses_a_wake():
    # The sleep notice was lost and the broker sent the node's "offline" last will: no "offline" alert
    # while it may just be asleep, only once it has missed its wake.
    y = Yard()
    y.conn.execute("UPDATE nodes SET state='offline', state_since=?, power_mode='eco', power=? WHERE id='blegw-bb'",
                   (T0, json.dumps({"mode": "eco", "sleep_s": 260})))
    y.hear(BISCUIT, T0 - 30_000, node="blegw-bb")
    out = _tick_aa(y, T0, T0 + 6 * MIN, heard=[PEPPER])
    assert titles(out) == []                         # within 260 s x 1.1 + 2 min: no gateway or dog alert
    out = _tick_aa(y, T0 + 6 * MIN + 5000, T0 + 7 * MIN, heard=[PEPPER])
    assert "Gateway blegw-bb is offline" in titles(out) and "Biscuit may have left the yard" in titles(out)

"""Collar checks (collars.py): scheduling, safety rules, results, low-battery alert, endpoints."""
import asyncio
import json

import pytest

from dogtrack import brokeradmin, collars
from dogtrack.ingest import Ingest
from test_presence import PEPPER, MIN, BISCUIT, T0, Yard


class Bus:
    def __init__(self):
        self.sent = []

    def __call__(self, topic, payload, retain=False, qos=1):
        self.sent.append((topic, json.loads(payload)))
        return True


def yard_with_fw(fw="0.4.0"):
    y = Yard()
    y.conn.execute("UPDATE nodes SET fw=?", (fw,))
    y.conn.execute("UPDATE ble_devices SET addr_type='random'")
    return y


def result(session, battery="3D", fw_rev="012.073-TRV6-009-9f772e-RAW", ok=True, reason="done"):
    res = [{"op": "read", "chr": "2a19", "ok": True, "value": battery}] if battery else []
    if fw_rev:
        res.append({"op": "read", "chr": "2a26", "ok": True, "value": fw_rev.encode().hex().upper()})
    return {"session": session, "ok": ok, "reason": reason, "duration_ms": 1400, "results": res}


def test_decode_battery_and_firmware():
    v = collars.decode(result("x")["results"])
    assert v == {"battery_pct": 61, "fw_rev": "012.073-TRV6-009-9f772e-RAW"}
    assert collars.decode([{"op": "read", "chr": "2a19", "ok": False, "error": 5}]) == {}


def test_scheduler_checks_one_collar_at_a_time_through_the_best_new_gateway():
    y, bus, alerts = yard_with_fw(), Bus(), []
    y.conn.execute("UPDATE nodes SET fw='0.3.0' WHERE id='blegw-bb'")
    c = collars.Collars(y.conn, bus, alerts.extend)
    y.hear(BISCUIT, T0, node="blegw-aa", rssi=-80)
    y.hear(BISCUIT, T0, node="blegw-bb", rssi=-60)       # stronger, but old firmware
    y.hear(PEPPER, T0, node="blegw-aa")
    c.tick(T0)
    assert len(bus.sent) == 1                          # one at a time
    topic, req = bus.sent[0]
    assert topic == "blegw/v1/blegw-aa/gatt/req" and req["target"] == {"addr": BISCUIT, "type": "random"}
    assert [s["chr"] for s in req["script"]] == ["2a19", "2a26"] and req["ttl_s"] <= 15
    c.tick(T0 + 5000)
    assert len(bus.sent) == 1                          # still waiting for the answer

    ing = Ingest(y.conn)
    ing.on_gatt = c.on_result
    ing.handle("blegw/v1/blegw-aa/gatt/evt", json.dumps(result(req["session"])).encode(), recv_ms=T0 + 6000)
    view = collars.collar_view(y.conn, BISCUIT)
    assert view["battery_pct"] == 61 and view["fw_rev"].startswith("012.073")
    assert view["check"]["ok"] is True and view["check"]["node_id"] == "blegw-aa"
    job = y.conn.execute("SELECT status, reason, ended FROM gatt_jobs").fetchone()
    assert (job["status"], job["reason"], job["ended"]) == ("done", "done", T0 + 6000)

    y.hear(PEPPER, T0 + 7000)
    c.tick(T0 + 7000)                                  # now Pepper
    assert len(bus.sent) == 2 and bus.sent[1][1]["target"]["addr"] == PEPPER
    c.on_result("blegw-aa", result(bus.sent[1][1]["session"], battery="50"), T0 + 9000)
    # nothing more for an hour
    y.hear(BISCUIT, T0 + 30 * MIN)
    y.hear(PEPPER, T0 + 30 * MIN)
    c.tick(T0 + 30 * MIN)
    assert len(bus.sent) == 2
    y.hear(BISCUIT, T0 + 61 * MIN)
    c.tick(T0 + 61 * MIN)
    assert len(bus.sent) == 3 and bus.sent[2][1]["target"]["addr"] == BISCUIT
    assert alerts == []


def test_never_checks_a_missing_or_walking_or_quiet_dog():
    y, bus = yard_with_fw(), Bus()
    c = collars.Collars(y.conn, bus)
    y.conn.execute("INSERT INTO dog_presence(addr, state, since, reminders) VALUES (?,?,?,0)", (PEPPER, "missing", T0))
    y.conn.execute("INSERT INTO dog_presence(addr, state, since, reminders) VALUES (?,?,?,0)", (BISCUIT, "walk", T0))
    y.hear(PEPPER, T0)
    y.hear(BISCUIT, T0)
    c.tick(T0)
    assert bus.sent == []
    with pytest.raises(collars.CheckRefused, match="at home"):
        c.start(PEPPER, T0)
    y.conn.execute("UPDATE dog_presence SET state='home'")
    with pytest.raises(collars.CheckRefused, match="20 seconds"):
        c.start(PEPPER, T0 + 25_000)                     # last heard 25 s ago
    y.conn.execute("UPDATE nodes SET fw='0.3.0'")
    with pytest.raises(collars.CheckRefused, match="0.4.0"):
        c.start(PEPPER, T0)


def test_failed_or_unanswered_check_is_logged_and_retried_later():
    y, bus = yard_with_fw(), Bus()
    c = collars.Collars(y.conn, bus)
    y.conn.execute("DELETE FROM dogs WHERE addr=?", (BISCUIT,))
    y.hear(PEPPER, T0)
    c.tick(T0)
    c.on_result("blegw-aa", {"session": bus.sent[0][1]["session"], "ok": False, "reason": "timeout",
                             "results": []}, T0 + 8000)
    ev = y.conn.execute("SELECT kind, payload FROM events WHERE kind='collar_check_failed'").fetchone()
    assert json.loads(ev["payload"]) == {"dog": "Pepper", "reason": "timeout"}
    y.hear(PEPPER, T0 + 5 * MIN)
    c.tick(T0 + 5 * MIN)
    assert len(bus.sent) == 1                          # waits 10 min after a failure
    y.hear(PEPPER, T0 + 11 * MIN)
    c.tick(T0 + 11 * MIN)
    assert len(bus.sent) == 2
    # no answer at all: given up after the TTL plus a grace period
    c.tick(T0 + 11 * MIN + 40_000)
    assert not c.pending
    assert y.conn.execute("SELECT reason FROM gatt_jobs ORDER BY requested DESC").fetchone()[0] == "no_answer"


def test_low_battery_alerts_once_per_drop():
    y, bus, alerts = yard_with_fw(), Bus(), []
    c = collars.Collars(y.conn, bus, alerts.extend)
    for t, pct in ((T0, "1E"), (T0 + 61 * MIN, "13"), (T0 + 122 * MIN, "12"), (T0 + 183 * MIN, "50"),
                   (T0 + 244 * MIN, "0A")):
        y.hear(PEPPER, t)
        sess = c.start(PEPPER, t)
        c.on_result("blegw-aa", result(sess, battery=pct), t + 2000)
    assert [a.title for a in alerts] == ["Pepper's collar battery is low"] * 2
    assert "19 %" in alerts[0].message and "10 %" in alerts[1].message
    assert y.conn.execute("SELECT count(*) FROM events WHERE kind='alert'").fetchone()[0] == 2


def test_gateway_ok_without_battery_counts_as_failed():
    y, bus = yard_with_fw(), Bus()
    c = collars.Collars(y.conn, bus)
    y.hear(PEPPER, T0)
    sess = c.start(PEPPER, T0)
    c.on_result("blegw-aa", result(sess, battery=None), T0 + 2000)
    assert collars.collar_view(y.conn, PEPPER)["check"] == {"at": T0 + 2000, "ok": False,
                                                          "reason": "battery_not_read", "node_id": "blegw-aa",
                                                          "ms": 1400}


def test_node_acls_include_gatt_topics():
    acls = brokeradmin.node_acls("blegw-a1b2c3")
    assert {"acltype": "subscribeLiteral", "topic": "blegw/v1/blegw-a1b2c3/gatt/req", "allow": True} in acls
    assert {"acltype": "publishClientSend", "topic": "blegw/v1/blegw-a1b2c3/gatt/evt", "allow": True} in acls


def test_endpoints(client):
    r = client.get("/api/v1/collar-checks").json()
    assert r["config"] == {"every_min": 60, "low_battery_pct": 20} and r["recent"] == []
    assert client.put("/api/v1/collar-checks", json={"every_min": 5}).status_code == 422
    assert client.put("/api/v1/collar-checks", json={"every_min": 0}).json()["config"]["every_min"] == 0
    assert client.put("/api/v1/collar-checks", json={"low_battery_pct": 70}).status_code == 422
    conn = client.app.state.conn
    conn.execute("INSERT INTO ble_devices(addr, profile, first_seen, last_seen) VALUES (?,?,?,?)",
                 (PEPPER, "tractive_dog6", T0, T0))
    assert client.post(f"/api/v1/dogs/{PEPPER}/check").status_code == 409          # not named
    client.put(f"/api/v1/dogs/{PEPPER}", json={"name": "Pepper"})
    r = client.post(f"/api/v1/dogs/{PEPPER}/check")
    assert r.status_code == 409 and "gateways" in r.json()["detail"]             # no MQTT in tests
    d = client.get("/api/v1/dogs").json()[0]
    assert d["collar"] == {"battery_pct": None, "battery_at": None, "fw_rev": None, "check": None}


def test_check_now_waits_for_the_result():
    y, bus = yard_with_fw(), Bus()
    c = collars.Collars(y.conn, bus)
    y.hear(PEPPER, T0)

    async def go():
        task = asyncio.create_task(c.check_now(PEPPER, T0))
        await asyncio.sleep(0)
        sess = bus.sent[0][1]["session"]
        c.on_result("blegw-aa", result(sess, battery="5A"), T0 + 3000)
        return await task

    out = asyncio.run(go())
    assert out["ok"] is True and out["battery_pct"] == 90 and out["node_id"] == "blegw-aa"


def test_decode_skips_malformed_results():
    bad = [None, "x", {"op": "read", "ok": True, "chr": 5, "value": "3D"}, {"op": "read", "ok": True, "chr": "2a19"},
           {"op": "read", "ok": True, "chr": "2a19", "value": "zz"}, {"op": "read", "ok": True, "chr": "2a19", "value": 61}]
    assert collars.decode(bad) == {} and collars.decode("nope") == {} and collars.decode(None) == {}


def test_malformed_result_still_ends_the_job_and_answers_check_now():
    y, bus = yard_with_fw(), Bus()
    c = collars.Collars(y.conn, bus)
    y.hear(PEPPER, T0)

    async def go():
        task = asyncio.create_task(c.check_now(PEPPER, T0))
        await asyncio.sleep(0)
        sess = bus.sent[0][1]["session"]
        ing = Ingest(y.conn)
        ing.on_gatt = c.on_result
        ing.handle("blegw/v1/blegw-aa/gatt/evt", json.dumps(
            {"session": sess, "ok": True, "results": [1, "x", {"op": "read"}], "duration_ms": "slow"}).encode(),
            recv_ms=T0 + 3000)
        return await asyncio.wait_for(task, 1)

    out = asyncio.run(go())
    assert out["ok"] is False and out["reason"] == "battery_not_read" and out["ms"] is None
    job = y.conn.execute("SELECT status, ended FROM gatt_jobs").fetchone()
    assert (job["status"], job["ended"]) == ("done", T0 + 3000)
    assert not c.pending

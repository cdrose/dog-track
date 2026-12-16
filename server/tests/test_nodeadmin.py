"""Adopting nodes (nodeadmin.py) and the broker account commands (brokeradmin.py), with a fake broker and
fake nodes."""
import asyncio
import json
import urllib.error

import pytest
from fastapi.testclient import TestClient

from dogtrack import nodeadmin
from dogtrack.app import create_app
from dogtrack.brokeradmin import CONTROL, SERVER_ROLE, BrokerError, DynSec, node_acls
from dogtrack.public import PublicApp
from support import API_HEADERS, make_settings


class FakeBroker:
    """Answers dynsec commands like Mosquitto 2.0 does (only what these tests need)."""

    def __init__(self):
        self.clients = {"dogtrack": {"roles": ["admin"], "password": "x"}}
        self.roles = {"admin": []}
        self.sent = []
        self.dynsec = None

    def publish(self, topic, payload, retain, qos):
        assert topic == CONTROL
        self.sent.append(json.loads(payload)["commands"])
        out = [self._do(c) for c in self.sent[-1]]
        asyncio.get_running_loop().call_soon(self.dynsec.on_response, json.dumps({"responses": out}).encode())
        return True

    def _do(self, c):
        r = {"command": c["command"], "correlationData": c["correlationData"]}
        cmd, user, role = c["command"], c.get("username"), c.get("rolename")
        if cmd == "createRole":
            if role in self.roles:
                return {**r, "error": "Role already exists"}
            self.roles[role] = list(c.get("acls", []))
        elif cmd == "addRoleACL":
            acl = {k: c[k] for k in ("acltype", "topic", "allow")}
            if any(a["topic"] == acl["topic"] and a["acltype"] == acl["acltype"] for a in self.roles[role]):
                return {**r, "error": "ACL with this topic already exists"}
            self.roles[role].append(acl)
        elif cmd == "getClient":
            cl = self.clients.get(user)
            if not cl:
                return {**r, "error": "Client not found"}
            r["data"] = {"client": {"username": user, "roles": [{"rolename": x} for x in cl["roles"]]}}
        elif cmd == "addClientRole":
            if role in self.clients[user]["roles"]:
                return {**r, "error": "Internal error"}
            self.clients[user]["roles"].append(role)
        elif cmd == "deleteClient":
            if self.clients.pop(user, None) is None:
                return {**r, "error": "Client not found"}
        elif cmd == "deleteRole":
            if self.roles.pop(role, None) is None:
                return {**r, "error": "Role not found"}
        elif cmd == "createClient":
            if user in self.clients:
                return {**r, "error": "Client already exists"}
            self.clients[user] = {"roles": [x["rolename"] for x in c["roles"]], "password": c["password"],
                                  "clientid": c["clientid"]}
        elif cmd == "listClients":
            r["data"] = {"clients": list(self.clients)}
        return r


class FakeNode:
    """Answers like the firmware's HTTP API: /info is open, everything else needs the token once adopted."""

    def __init__(self, node_id="blegw-a1b2c3", fw="0.3.0", token=None):
        self.node_id, self.fw, self.token, self.mqtt = node_id, fw, token, None
        self.tokens_seen = []                   # (host, path, token) for every request that carried one
        self.claim_fails = False

    def request(self, host, path, body=None, token=None, timeout=5.0):
        if token:
            self.tokens_seen.append((host, path, token))
        if path == "info":
            if self.fw < "0.3":
                raise urllib.error.HTTPError(f"http://{host}/api/v1/info", 404, "Not Found", {}, None)
            return {"node_id": self.node_id, "project": "blegw", "fw": self.fw, "mac": "30:AE:A4:A1:B2:C3",
                    "adopted": self.token is not None}
        if self.token is not None and token != self.token:
            raise urllib.error.HTTPError(f"http://{host}/api/v1/{path}", 401, "Unauthorized", {}, None)
        if path == "status":
            return {"node_id": self.node_id, "mac": "x", "firmware": {"project": "blegw", "version": self.fw}}
        if path == "claim":
            if self.claim_fails:
                raise OSError("timed out")
            self.token, self.mqtt = body["token"], body["mqtt"]
            return {"ok": True, "node_id": self.node_id, "adopted": True}
        raise AssertionError(path)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    broker, node = FakeBroker(), FakeNode()
    monkeypatch.setattr(nodeadmin, "_request", node.request)
    settings = make_settings(tmp_path, node_mqtt_uri="mqtt://192.168.1.10:1883", node_subnet="192.168.1.48/30")
    app = create_app(settings, start_mqtt=False)
    with TestClient(app, headers=API_HEADERS) as admin:
        app.state.dynsec = broker.dynsec = DynSec(broker.publish, "dogtrack")
        app.state.conn.execute("INSERT INTO nodes(id, state) VALUES ('blegw-a1b2c3', 'online')")
        yield admin, broker, node, TestClient(PublicApp(app, None))


def test_server_role_is_set_up_once():
    broker = FakeBroker()

    async def run():
        broker.dynsec = DynSec(broker.publish, "dogtrack")
        await broker.dynsec.ensure_server_role()
        await broker.dynsec.ensure_server_role()          # again: no "Internal error" from a duplicate role
    asyncio.run(run())
    assert broker.clients["dogtrack"]["roles"] == ["admin", SERVER_ROLE]
    assert broker.roles[SERVER_ROLE] == [{"acltype": "publishClientSend", "topic": "blegw/v1/#", "allow": True}]
    assert len(broker.sent) == 3                          # 2nd run: no addClientRole call
    assert [c["command"] for c in broker.sent[2]] == ["createRole", "addRoleACL", "getClient"]


def test_node_acls_cover_only_its_own_topics():
    acls = node_acls("blegw-a1b2c3")
    assert all(a["topic"].startswith("blegw/v1/blegw-a1b2c3/") for a in acls)
    assert {a["topic"].rsplit("blegw-a1b2c3/", 1)[1] for a in acls if a["acltype"] == "subscribeLiteral"} == {"config", "cmd", "gatt/req"}
    assert not any("#" in a["topic"] or "+" in a["topic"] for a in acls)


def test_adopt_gives_the_node_an_account_and_a_token(env):
    admin, broker, node, pub = env
    r = admin.post("/api/v1/gateways/adopt", json={"host": "192.168.1.50"})
    assert r.status_code == 200, r.text
    assert r.json() == {"node_id": "blegw-a1b2c3", "host": "192.168.1.50", "fw": "0.3.0", "rekeyed": False}
    acct = broker.clients["blegw-a1b2c3"]
    assert acct["clientid"] == "blegw-a1b2c3" and acct["roles"] == ["node-blegw-a1b2c3"]
    assert node.mqtt == {"uri": "mqtt://192.168.1.10:1883", "user": "blegw-a1b2c3", "pass": acct["password"]}
    assert len(node.token) >= 32
    assert admin.get("/api/v1/nodes/blegw-a1b2c3/token").json()["token"] == node.token
    # the token never shows up in listings, and the read-only port can't reach any of this
    nodes = admin.get("/api/v1/nodes").json()
    assert nodes[0]["adopted"] == 1 and node.token not in json.dumps(nodes)
    assert node.token not in pub.get("/api/v1/nodes").text
    assert pub.get("/api/v1/nodes/blegw-a1b2c3/token").status_code == 404
    assert pub.get("/api/v1/gateways/scan").status_code == 404
    assert pub.post("/api/v1/gateways/adopt", json={"host": "192.168.1.50"}).status_code == 405
    assert pub.delete("/api/v1/nodes/blegw-a1b2c3/access").status_code == 405

    # re-key with the stored token: new token and password
    old_token, old_pass = node.token, acct["password"]
    r = admin.post("/api/v1/gateways/adopt", json={"host": "192.168.1.50"})
    assert r.status_code == 200 and r.json()["rekeyed"] is True
    assert node.token != old_token and broker.clients["blegw-a1b2c3"]["password"] != old_pass

    # revoke deletes the broker account; adopting again brings it back
    assert admin.delete("/api/v1/nodes/blegw-a1b2c3/access").status_code == 200
    assert "blegw-a1b2c3" not in broker.clients and "node-blegw-a1b2c3" not in broker.roles
    assert admin.get("/api/v1/nodes").json()[0]["adopted"] == 0
    assert admin.post("/api/v1/gateways/adopt", json={"host": "192.168.1.50"}).status_code == 200
    assert admin.get("/api/v1/nodes").json()[0]["adopted"] == 1
    kinds = [e["kind"] for e in admin.get("/api/v1/events").json()]
    assert kinds.count("node_adopted") == 3 and "node_revoked" in kinds


class FakeMqtt:
    def __init__(self):
        self.connected, self.sent = True, []

    def publish(self, *args):
        self.sent.append(args)
        return True


def test_delete_a_retired_node(env):
    admin, broker, node, pub = env
    app, nid = admin.app, "blegw-a1b2c3"
    conn, mqtt = app.state.conn, FakeMqtt()
    app.state.mqtt = mqtt
    try:
        assert admin.post("/api/v1/gateways/adopt", json={"host": "192.168.1.50"}).status_code == 200
        app.state.ingest.handle(f"blegw/v1/{nid}/status", b'{"state":"online","name":"Porch"}')
        conn.execute("INSERT INTO ble_device_nodes(addr, node_id) VALUES ('AA:BB', ?), ('AA:BB', 'blegw-0000ff')", (nid,))
        conn.execute("INSERT INTO sightings_raw(ts, node_id, addr, rssi) VALUES (1, ?, 'AA:BB', -70)", (nid,))
        url = f"/api/v1/nodes/{nid}"
        assert pub.delete(url).status_code == 405                              # not on the read-only port
        assert admin.delete("/api/v1/nodes/blegw-ffffff").status_code == 404
        r = admin.delete(url)
        assert r.status_code == 409 and "revoke" in r.json()["detail"]         # still adopted
        assert admin.delete(url + "/access").status_code == 200
        r = admin.delete(url)
        assert r.status_code == 409 and "reporting" in r.json()["detail"]      # still online
        app.state.ingest.handle(f"blegw/v1/{nid}/status", b'{"state":"offline"}')
        mqtt.connected = False
        assert admin.delete(url).status_code == 503                            # its retained status would bring it back
        assert len(admin.get("/api/v1/nodes").json()) == 1 and mqtt.sent == []
        mqtt.connected = True
        assert admin.delete(url).json() == {"node_id": nid, "deleted": True}
        assert mqtt.sent == [(f"blegw/v1/{nid}/status", "", True, 1), (f"blegw/v1/{nid}/config", "", True, 1)]
        assert admin.get("/api/v1/nodes").json() == []
        assert [r["node_id"] for r in conn.execute("SELECT node_id FROM ble_device_nodes")] == ["blegw-0000ff"]
        assert conn.execute("SELECT count(*) FROM sightings_raw").fetchone()[0] == 1     # history is kept
        ev = admin.get("/api/v1/events").json()[0]
        assert ev["kind"] == "node_deleted" and "Porch" in json.dumps(ev["payload"])
        app.state.ingest.handle(f"blegw/v1/{nid}/status", b"")                 # the broker echoes the cleared status
        assert admin.get("/api/v1/nodes").json() == []
        # adopting it again brings it back, with the token kept from before
        assert admin.post("/api/v1/gateways/adopt", json={"host": "192.168.1.50"}).json()["rekeyed"] is True
        app.state.ingest.handle(f"blegw/v1/{nid}/status", b'{"state":"online"}')
        assert [(n["id"], n["state"], n["adopted"]) for n in admin.get("/api/v1/nodes").json()] == [(nid, "online", 1)]
    finally:
        app.state.mqtt = None


def test_adopt_refusals(env):
    admin, broker, node, _ = env
    node.token = "x" * 40                                  # adopted by someone else
    r = admin.post("/api/v1/gateways/adopt", json={"host": "192.168.1.50"})
    assert r.status_code == 409 and "BOOT" in r.json()["detail"]
    r = admin.post("/api/v1/gateways/adopt", json={"host": "192.168.1.50", "current_token": "y" * 40})
    assert r.status_code == 409                            # wrong current token
    r = admin.post("/api/v1/gateways/adopt", json={"host": "192.168.1.50", "current_token": "x" * 40})
    assert r.status_code == 200                            # right one
    node.token, node.fw = None, "0.2.1"
    r = admin.post("/api/v1/gateways/adopt", json={"host": "192.168.1.50"})
    assert r.status_code == 409 and "0.3.0" in r.json()["detail"]
    for host in ("8.8.8.8", "127.0.0.1", "node.local", "192.168.1.50/24"):
        assert admin.post("/api/v1/gateways/adopt", json={"host": host}).status_code in (400, 422), host


def test_scan_lists_nodes_old_and_new(env):
    admin, broker, node, _ = env
    r = admin.get("/api/v1/gateways/scan")             # 192.168.1.48/30: two hosts, both "answer"
    assert r.status_code == 200
    found = r.json()
    assert [f["host"] for f in found] == ["192.168.1.49", "192.168.1.50"]
    assert found[0]["node_id"] == "blegw-a1b2c3" and found[0]["ours"] is False


def test_existing_node_roles_get_the_gatt_acls():
    broker = FakeBroker()
    old = [a for a in node_acls("blegw-a1b2c3") if "gatt" not in a["topic"]]      # adopted before fw 0.4.0
    broker.roles["node-blegw-a1b2c3"] = list(old)
    broker.clients["blegw-a1b2c3"] = {"roles": ["node-blegw-a1b2c3"], "password": "x"}

    async def run():
        broker.dynsec = DynSec(broker.publish, "dogtrack")
        assert await broker.dynsec.ensure_node_acls() == ["blegw-a1b2c3"]
        await broker.dynsec.ensure_node_acls()            # again: "already exists" is fine
    asyncio.run(run())
    assert sorted(a["topic"] for a in broker.roles["node-blegw-a1b2c3"]) == sorted(
        a["topic"] for a in node_acls("blegw-a1b2c3"))


def test_readopt_checks_the_token_before_replacing_the_broker_account(env):
    admin, broker, node, _ = env
    assert admin.post("/api/v1/gateways/adopt", json={"host": "192.168.1.50"}).status_code == 200
    password = broker.clients["blegw-a1b2c3"]["password"]
    node.token = "z" * 40                                  # reset and adopted elsewhere since
    sent = len(broker.sent)
    r = admin.post("/api/v1/gateways/adopt", json={"host": "192.168.1.50"})
    assert r.status_code == 409 and "BOOT" in r.json()["detail"]
    assert len(broker.sent) == sent and broker.clients["blegw-a1b2c3"]["password"] == password   # untouched


def test_claim_failing_after_the_broker_change_says_to_adopt_again(env):
    admin, broker, node, _ = env
    assert admin.post("/api/v1/gateways/adopt", json={"host": "192.168.1.50"}).status_code == 200
    node.claim_fails = True
    r = admin.post("/api/v1/gateways/adopt", json={"host": "192.168.1.50"})
    assert r.status_code == 504
    assert "adopted again" in r.json()["detail"] and "BOOT" in r.json()["detail"]


def test_stored_token_goes_only_to_the_address_the_node_was_adopted_at(env):
    admin, broker, node, _ = env
    assert admin.post("/api/v1/gateways/adopt", json={"host": "192.168.1.50"}).status_code == 200
    token = node.token
    node.tokens_seen.clear()
    r = admin.post("/api/v1/gateways/adopt", json={"host": "192.168.1.49"})    # same id, another address
    assert r.status_code == 409 and "192.168.1.50" in r.json()["detail"]
    assert node.tokens_seen == []                          # the stored token wasn't sent there
    r = admin.post("/api/v1/gateways/adopt", json={"host": "192.168.1.49", "current_token": token})
    assert r.status_code == 200 and r.json()["host"] == "192.168.1.49"


def test_revoke_only_nodes_this_server_adopted(env):
    admin, broker, node, _ = env
    assert admin.delete("/api/v1/nodes/dogtrack/access").status_code == 400          # the server's own account
    assert admin.delete("/api/v1/nodes/blegw-ffffff/access").status_code == 404      # never adopted here
    assert "dogtrack" in broker.clients and broker.sent == []

    async def run():
        broker.dynsec = DynSec(broker.publish, "dogtrack")
        with pytest.raises(BrokerError):
            await broker.dynsec.remove_node("dogtrack")
    asyncio.run(run())
    assert "dogtrack" in broker.clients

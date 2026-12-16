"""Adopting gateway nodes: give each one its own broker account and an access token for its HTTP API.

Adoption (POST /api/v1/gateways/adopt) for a node at some LAN address:
  1. GET http://<host>/api/v1/info (always open) for its node id and whether it is already adopted.
  2. A node that is already adopted needs its current token: the one given, or this server's copy, but
     only if the node is still at the address it was adopted at (the stored token is never sent anywhere
     else). The token is checked first with an authenticated no-op (GET /api/v1/status), so a wrong token
     fails before anything changes.
  3. New random MQTT password -> (re)create the node's broker account and role (brokeradmin.py).
  4. New random access token -> POST http://<host>/api/v1/claim {"token", "mqtt": {uri, user, pass}}.
  5. Keep the token (node_secrets table; never returned by GET /nodes) so the server and the Cockpit page
     can use the node's API later. The MQTT password isn't kept: re-adopting sets a new one.

A node whose token is lost can be reset by holding its BOOT button for 10 s (firmware auth.c).
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import secrets
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from .brokeradmin import NODE_ID_RE, BrokerError
from .util import now_ms, parse_version, version_str

SCAN_MAX_HOSTS = 1024                                      # addresses in DOGTRACK_NODE_SUBNET
SCAN_MAX_PREFIX = 32 - (SCAN_MAX_HOSTS - 1).bit_length()   # i.e. at most a /22
MIN_FW = (0, 3, 0)                                         # first firmware with access tokens
RESET_HINT = "hold the node's BOOT button for 10 s to reset it, then adopt it again"
_pool = ThreadPoolExecutor(max_workers=64, thread_name_prefix="nodeapi")


class AdoptError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def check_host(host: str) -> str:
    """Only plain private/link-local IPv4 addresses: this makes requests from inside the server."""
    try:
        ip = ipaddress.IPv4Address(host.strip())
    except ValueError:
        raise AdoptError(400, "give the node's IPv4 address, e.g. 192.168.1.50") from None
    if not (ip.is_private or ip.is_link_local) or ip.is_loopback or ip.is_unspecified:
        raise AdoptError(400, "the node must be on the local network")
    return str(ip)


def _request(host: str, path: str, body: dict | None = None, token: str | None = None, timeout: float = 5.0):
    headers = {"Content-Type": "application/json"} if body is not None else {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(f"http://{host}/api/v1/{path}", headers=headers, method="POST" if body is not None else "GET",
                                 data=json.dumps(body).encode() if body is not None else None)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def node_info(host: str, timeout: float = 4.0) -> dict | None:
    """The node's open /info, or None if nothing that looks like a blegw node answers there."""
    try:
        info = _request(host, "info", timeout=timeout)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            return None
        try:                            # firmware before 0.3.0 has no /info (and no access control)
            s = _request(host, "status", timeout=timeout)
            info = {"node_id": s["node_id"], "mac": s.get("mac"), "project": s["firmware"]["project"],
                    "fw": s["firmware"]["version"], "adopted": False}
        except (OSError, ValueError, KeyError, TypeError):
            return None
    except (OSError, ValueError):
        return None
    if not isinstance(info, dict) or info.get("project") != "blegw" or not NODE_ID_RE.match(str(info.get("node_id"))):
        return None
    return info


def _error_text(e: urllib.error.HTTPError) -> str:
    try:
        return str(json.load(e).get("error", "")) or str(e.code)
    except (ValueError, AttributeError, TypeError, OSError):
        return str(e.code)


def _check_token(host: str, token: str) -> None:
    """An authenticated no-op: does the node at `host` accept `token`?"""
    try:
        _request(host, "status", token=token, timeout=5)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise AdoptError(409, f"the node didn't accept the access token. Give its current token, or {RESET_HINT}.") from None
        raise AdoptError(502, f"the node refused: {_error_text(e)}") from None
    except OSError as e:
        raise AdoptError(504, f"no answer from the node ({e})") from None


def _claim(host: str, token: str, mqtt: dict, current: str | None) -> dict:
    try:
        return _request(host, "claim", {"token": token, "mqtt": mqtt}, token=current, timeout=8)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise AdoptError(409, "the node didn't accept the access token") from None
        raise AdoptError(502, f"the node refused: {_error_text(e)}") from None
    except OSError as e:
        raise AdoptError(504, f"no answer from the node ({e})") from None


async def _run(fn, *args):
    return await asyncio.get_running_loop().run_in_executor(_pool, fn, *args)


async def adopt(state, host: str, current_token: str | None = None) -> dict:
    host = check_host(host)
    if not state.dynsec:
        raise AdoptError(503, "this server isn't managing broker accounts (no MQTT admin connection)")
    if not state.settings.node_mqtt_uri:
        raise AdoptError(503, "DOGTRACK_NODE_MQTT_URI isn't set, so nodes can't be told where the broker is")
    info = await _run(node_info, host)
    if not info:
        raise AdoptError(404, f"no blegw node answers at {host}")
    node_id = info["node_id"]
    if parse_version(info.get("fw")) < MIN_FW:
        raise AdoptError(409, f"{node_id} runs firmware {info.get('fw')}; update it to {version_str(MIN_FW)} or later first")
    auth = None
    if info.get("adopted"):
        auth = (current_token or "").strip() or None
        if not auth:
            known = state.conn.execute("SELECT api_token, host FROM node_secrets WHERE node_id=?", (node_id,)).fetchone()
            if known and known["host"] == host:
                auth = known["api_token"]
            elif known:
                raise AdoptError(409, f"{node_id} was adopted at {known['host']}, not {host}, so this server won't send "
                                      "the stored token there. If it really is the same node, give its current token; "
                                      f"otherwise {RESET_HINT}.")
            else:
                raise AdoptError(409, f"{node_id} is already adopted and this server doesn't have its token. Give its "
                                      f"current token, or {RESET_HINT}.")
        await _run(_check_token, host, auth)          # before the broker account is replaced

    token = secrets.token_urlsafe(32)
    mqtt_pass = secrets.token_urlsafe(24)
    try:
        await state.dynsec.set_node(node_id, mqtt_pass)
    except BrokerError as e:
        raise AdoptError(502, f"broker: {e}") from None
    try:
        await _run(_claim, host, token, {"uri": state.settings.node_mqtt_uri, "user": node_id, "pass": mqtt_pass}, auth)
    except AdoptError as e:
        # The broker already has the new password, so the node can't connect with its old one.
        raise AdoptError(e.status, f"{e} The broker account was already renewed, so {node_id} can't connect until "
                                   f"it is adopted again. Try again; if that keeps failing, {RESET_HINT}.") from None

    now = now_ms()
    state.conn.execute("INSERT INTO node_secrets(node_id, api_token, adopted_at, host) VALUES (?,?,?,?) "
                       "ON CONFLICT(node_id) DO UPDATE SET api_token=excluded.api_token, adopted_at=excluded.adopted_at, "
                       "host=excluded.host, revoked_at=NULL", (node_id, token, now, host))
    state.conn.execute("INSERT INTO events(ts, kind, severity, node_id, payload) VALUES (?,?,?,?,?)",
                       (now, "node_adopted", "info", node_id, json.dumps({"host": host, "fw": info.get("fw"),
                                                                          "rekeyed": bool(info.get("adopted"))})))
    return {"node_id": node_id, "host": host, "fw": info.get("fw"), "rekeyed": bool(info.get("adopted"))}


async def revoke(state, node_id: str) -> None:
    """Remove the node's broker account: it can no longer connect. The API token is kept so the node
    can be adopted again later without a reset. Only for nodes this server adopted."""
    if not NODE_ID_RE.match(node_id):
        raise AdoptError(400, "not a node id")
    if not state.conn.execute("SELECT 1 FROM node_secrets WHERE node_id=?", (node_id,)).fetchone():
        raise AdoptError(404, "this server hasn't adopted that node")
    if not state.dynsec:
        raise AdoptError(503, "this server isn't managing broker accounts")
    try:
        await state.dynsec.remove_node(node_id)
    except BrokerError as e:
        raise AdoptError(502, f"broker: {e}") from None
    now = now_ms()
    state.conn.execute("UPDATE node_secrets SET revoked_at=? WHERE node_id=?", (now, node_id))
    state.conn.execute("INSERT INTO events(ts, kind, severity, node_id) VALUES (?,?,?,?)",
                       (now, "node_revoked", "warning", node_id))


def delete(state, node_id: str) -> None:
    """Take a retired node off the list. It must be revoked (or never adopted) and not reporting. Its past
    readings and events stay until they age out. The API token is kept, as in revoke()."""
    r = state.conn.execute("SELECT n.name, n.state, (s.node_id IS NOT NULL AND s.revoked_at IS NULL) AS adopted "
                           "FROM nodes n LEFT JOIN node_secrets s ON s.node_id = n.id WHERE n.id=?", (node_id,)).fetchone()
    if not r:
        raise AdoptError(404, "unknown node")
    if r["adopted"]:
        raise AdoptError(409, "still adopted: revoke it first")
    if r["state"] in ("online", "sleeping"):
        raise AdoptError(409, "still reporting: switch it off first, then try again in a minute")
    if state.mqtt:
        # The broker keeps the node's last status (its "offline" will) and replays it whenever this server
        # connects, which would put the node back on the list: clear it, and the config kept for the node.
        if not state.mqtt.connected:
            raise AdoptError(503, "not connected to the broker: try again in a moment")
        for topic in ("status", "config"):
            if state.mqtt.publish(f"blegw/v1/{node_id}/{topic}", "", True, 1) is False:
                raise AdoptError(503, "the broker didn't take the request: try again in a moment")
    state.conn.execute("DELETE FROM ble_device_nodes WHERE node_id=?", (node_id,))
    state.conn.execute("DELETE FROM nodes WHERE id=?", (node_id,))
    state.ingest.forget_node(node_id)
    state.conn.execute("INSERT INTO events(ts, kind, severity, node_id, payload) VALUES (?,?,?,?,?)",
                       (now_ms(), "node_deleted", "info", node_id, json.dumps({"name": r["name"]})))


async def scan(state) -> list[dict]:
    subnet = state.settings.node_subnet
    if not subnet:
        raise AdoptError(503, "DOGTRACK_NODE_SUBNET isn't set (e.g. 192.168.1.0/24)")
    try:
        net = ipaddress.IPv4Network(subnet, strict=False)
    except ValueError:
        raise AdoptError(503, f"DOGTRACK_NODE_SUBNET {subnet!r} isn't a network") from None
    if net.num_addresses > SCAN_MAX_HOSTS:
        raise AdoptError(503, f"DOGTRACK_NODE_SUBNET is too large to scan (at most /{SCAN_MAX_PREFIX}, "
                              f"{SCAN_MAX_HOSTS} addresses)")
    hosts = [str(h) for h in net.hosts()]
    infos = await asyncio.gather(*(_run(node_info, h, 1.5) for h in hosts))
    ours = {r["node_id"] for r in state.conn.execute("SELECT node_id FROM node_secrets WHERE revoked_at IS NULL")}
    out = []
    for host, info in zip(hosts, infos):
        if info:
            out.append({"host": host, "node_id": info["node_id"], "mac": info.get("mac"), "fw": info.get("fw"),
                        "adopted": bool(info.get("adopted")), "ours": info["node_id"] in ours})
    return out

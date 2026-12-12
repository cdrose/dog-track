"""Broker accounts, managed through Mosquitto's dynamic-security plugin.

The server's own MQTT account ("dogtrack") is the dynsec admin, created when the broker first starts
(deploy/mosquitto/init.sh). Over MQTT it then manages:

  role dogtrack-server   may publish anything under blegw/v1/ (node config, commands)
  client <node id>       one per adopted node; the client id must equal the username
  role node-<node id>    that node's own topics only: it publishes status/telemetry/adv/census/cmd/result/
                         gatt/evt and subscribes to its config, cmd and gatt/req. It can't see or write any other node's topics.

Anonymous clients are refused by the broker. Commands go to $CONTROL/dynamic-security/v1 and answers come
back on .../response, matched up by correlationData.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import re

from .util import Publish

log = logging.getLogger("dogtrack.broker")

CONTROL = "$CONTROL/dynamic-security/v1"
RESPONSE = CONTROL + "/response"
SERVER_ROLE = "dogtrack-server"
NODE_ID_RE = re.compile(r"^blegw-[0-9a-f]{6}$")

NODE_PUBLISH = ("status", "telemetry", "adv", "census", "cmd/result", "gatt/evt")
NODE_SUBSCRIBE = ("config", "cmd", "gatt/req")


class BrokerError(RuntimeError):
    pass


def node_role(node_id: str) -> str:
    return f"node-{node_id}"


def node_acls(node_id: str) -> list[dict]:
    base = f"blegw/v1/{node_id}/"
    return ([{"acltype": "publishClientSend", "topic": base + t, "allow": True} for t in NODE_PUBLISH]
            + [{"acltype": "subscribeLiteral", "topic": base + t, "allow": True} for t in NODE_SUBSCRIBE])


SERVER_ACLS = [{"acltype": "publishClientSend", "topic": "blegw/v1/#", "allow": True}]


class DynSec:
    """Request/response over MQTT. publish(topic, payload, retain, qos) is MqttLink.publish."""

    def __init__(self, publish: Publish, server_user: str):
        self._publish = publish
        self.server_user = server_user
        self._seq = itertools.count(1)
        self._pending: dict[str, tuple[asyncio.Future, list]] = {}

    # called on the asyncio loop with each message on RESPONSE
    def on_response(self, payload: bytes) -> None:
        try:
            responses = json.loads(payload)["responses"]
        except (ValueError, KeyError, TypeError):
            log.warning("unreadable dynsec response")
            return
        for r in responses:
            cid, _, idx = str(r.get("correlationData", "")).partition(":")
            entry = self._pending.get(cid)
            if not entry or not idx.isdigit():
                continue
            fut, results = entry
            if int(idx) < len(results):
                results[int(idx)] = r
            if all(x is not None for x in results) and not fut.done():
                fut.set_result(results)

    async def call(self, *commands: dict, timeout: float = 5.0) -> list[dict]:
        """Send commands in one message; returns the responses in order (each may carry "error")."""
        cid = f"dt{next(self._seq)}"
        cmds = [dict(c, correlationData=f"{cid}:{i}") for i, c in enumerate(commands)]
        fut = asyncio.get_running_loop().create_future()
        self._pending[cid] = (fut, [None] * len(cmds))
        try:
            if not self._publish(CONTROL, json.dumps({"commands": cmds}), False, 1):
                raise BrokerError("not connected to the broker")
            try:
                return await asyncio.wait_for(fut, timeout)
            except asyncio.TimeoutError:
                raise BrokerError("the broker didn't answer (is the dynamic-security plugin loaded, "
                                  "and is the server account its admin?)") from None
        finally:
            self._pending.pop(cid, None)

    @staticmethod
    def _check(responses: list[dict], ignore: tuple[str, ...] = ()) -> None:
        for r in responses:
            err = r.get("error")
            if err and not any(s in err for s in ignore):
                raise BrokerError(f"{r.get('command')}: {err}")

    async def ensure_server_role(self) -> None:
        """Give the server account the right to publish node configs and commands (idempotent)."""
        res = await self.call(
            {"command": "createRole", "rolename": SERVER_ROLE, "textname": "dogtrack server"},
            *({"command": "addRoleACL", "rolename": SERVER_ROLE, **a} for a in SERVER_ACLS),
            {"command": "getClient", "username": self.server_user},
        )
        self._check(res, ignore=("already",))
        roles = [r.get("rolename") for r in res[-1].get("data", {}).get("client", {}).get("roles", [])]
        if SERVER_ROLE not in roles:      # adding a role the client already has fails with "Internal error"
            self._check(await self.call(
                {"command": "addClientRole", "username": self.server_user, "rolename": SERVER_ROLE}))
        log.info("broker: server account %r has role %s", self.server_user, SERVER_ROLE)

    async def set_node(self, node_id: str, password: str) -> None:
        """(Re)create the node's account and role with a new password. Kicks off any current session."""
        if not NODE_ID_RE.match(node_id):
            raise BrokerError(f"not a node id: {node_id!r}")
        role = node_role(node_id)
        res = await self.call(
            {"command": "deleteClient", "username": node_id},
            {"command": "deleteRole", "rolename": role},
            {"command": "createRole", "rolename": role, "textname": f"blegw node {node_id}", "acls": node_acls(node_id)},
            {"command": "createClient", "username": node_id, "clientid": node_id, "password": password,
             "textname": f"blegw node {node_id}", "roles": [{"rolename": role}]},
        )
        self._check(res[:2], ignore=("not found",))
        self._check(res[2:])

    async def ensure_node_acls(self) -> list[str]:
        """Add ACLs introduced after a node was adopted (gatt/*) to every node role. Idempotent."""
        updated = []
        for node_id in sorted(await self.node_accounts()):
            res = await self.call(*({"command": "addRoleACL", "rolename": node_role(node_id), **a}
                                    for a in node_acls(node_id)))
            self._check(res, ignore=("already",))
            updated.append(node_id)
        return updated

    async def remove_node(self, node_id: str) -> None:
        """Delete a node's account and role. Only node ids: never the server's own account."""
        if not NODE_ID_RE.match(node_id) or node_id == self.server_user:
            raise BrokerError(f"not a node id: {node_id!r}")
        res = await self.call({"command": "deleteClient", "username": node_id},
                              {"command": "deleteRole", "rolename": node_role(node_id)})
        self._check(res, ignore=("not found",))

    async def node_accounts(self) -> set[str]:
        res = await self.call({"command": "listClients", "verbose": False, "count": -1, "offset": 0})
        self._check(res)
        names = res[0].get("data", {}).get("clients", [])
        return {n for n in names if isinstance(n, str) and NODE_ID_RE.match(n)}

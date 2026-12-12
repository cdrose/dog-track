"""The server is the source of truth for the nodes' reporting config: track rules come from the
device profiles. Nodes report the config version they run in their status; when it differs from
the desired version, the server publishes the desired config (retained) to blegw/v1/{node}/config.
Broker address and node name stay local to each node and are never sent from here."""
from __future__ import annotations

import json
import time
import zlib

from .ble.profiles import PROFILES
from .util import Publish

DEFAULTS = {"batch_ms": 300, "census_s": 15, "census_max": 128, "telemetry_s": 30}
RETRY_S = 60
RESYNC_S = 300     # at most one resync request per node per 5 min


def desired_config() -> dict:
    cfg = dict(DEFAULTS)
    cfg["track"] = [p.track_rule for p in PROFILES]
    body = json.dumps(cfg, sort_keys=True, separators=(",", ":"))
    cfg["version"] = zlib.crc32(body.encode()) & 0x7FFFFFFF   # content-derived: changes when rules change
    return cfg


class NodeConfigPusher:
    def __init__(self, publish: Publish):
        self._publish = publish
        self._last_push: dict[str, float] = {}
        self._last_resync: dict[str, float] = {}
        self.desired = desired_config()

    def check(self, node_id: str, reported_version: int | None) -> bool:
        """Push the desired config if the node runs something else. Returns True if pushed."""
        if reported_version == self.desired["version"]:
            return False
        now = time.monotonic()
        if now - self._last_push.get(node_id, -1e9) < RETRY_S:
            return False
        self._last_push[node_id] = now
        self._publish(f"blegw/v1/{node_id}/config", json.dumps(self.desired, separators=(",", ":")), True, 1)
        return True

    def resync(self, node_id: str) -> bool:
        """Ask a node to resend every device payload once. Nodes send a payload only when it changes,
        so a server that lost its state (fresh DB) would otherwise never learn static adverts."""
        now = time.monotonic()
        if now - self._last_resync.get(node_id, -1e9) < RESYNC_S:
            return False
        self._last_resync[node_id] = now
        cmd = {"id": f"resync-{int(time.time())}", "op": "resync"}
        self._publish(f"blegw/v1/{node_id}/cmd", json.dumps(cmd, separators=(",", ":")), False, 1)
        return True

"""Alerts: what presence.py and collars.py decide to tell the phones, and how each one is recorded.

`Watch.tick()` and the collar checks return Alert objects; notify.py pushes them. Every alert is also
written to `events` (kind "alert") by log_alert(), whether or not pushing is set up, so the Events tab
shows what would have been sent."""
from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, field

log = logging.getLogger("dogtrack.alerts")

# ntfy priorities: 5 max/urgent (can break through Do Not Disturb), 4 high, 3 default, 2 low
URGENT, HIGH, DEFAULT, LOW = 5, 4, 3, 2
SEVERITY = {URGENT: "urgent", HIGH: "warning", DEFAULT: "info", LOW: "info"}


@dataclass
class Alert:
    title: str
    message: str
    priority: int
    tags: list[str] = field(default_factory=list)
    kind: str = "dog"            # dog / gateway / collar / system / test
    addr: str | None = None
    node_id: str | None = None


def log_alert(conn: sqlite3.Connection, a: Alert, now: int) -> None:
    """Every alert becomes an `alert` event, whether or not pushing is on."""
    conn.execute("INSERT INTO events(ts, kind, severity, node_id, addr, payload) VALUES (?,?,?,?,?,?)",
                 (now, "alert", SEVERITY.get(a.priority, "info"), a.node_id, a.addr,
                  json.dumps({"title": a.title, "message": a.message, "priority": a.priority, "about": a.kind})))
    log.info("alert p%d %s: %s", a.priority, a.title, a.message)


def fmt_dur(ms: int) -> str:
    m = round(ms / 60_000)
    if m < 60:
        return f"{m} min"
    return f"{m // 60} h {m % 60} min" if m % 60 else f"{m // 60} h"

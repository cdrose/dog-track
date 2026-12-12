"""Periodic jobs: 1-minute sensor aggregates, retention of raw data and of devices no longer around."""
from __future__ import annotations

import logging
import sqlite3
from typing import Callable, Iterable

from .db import get_setting, set_setting

log = logging.getLogger("dogtrack.maint")

MINUTE = 60_000
DAY = 86_400_000
EVENT_DAYS = 90


def downsample(conn: sqlite3.Connection, now: int) -> int:
    """Aggregate complete minutes since the last run into sensor_readings_1m. Returns rows written."""
    upto = (now // MINUTE) * MINUTE                     # start of the current (incomplete) minute
    start = int(get_setting(conn, "downsample_upto") or (upto - 120 * MINUTE))
    if start >= upto:
        return 0
    cur = conn.execute(
        "INSERT OR REPLACE INTO sensor_readings_1m(addr, ts_minute, n, temp_min, temp_mean, temp_max, "
        "hum_min, hum_mean, hum_max) "
        "SELECT addr, (ts / 60000) * 60000 AS m, count(*), min(temp_c), round(avg(temp_c), 2), max(temp_c), "
        "min(humidity_pct), round(avg(humidity_pct), 2), max(humidity_pct) "
        "FROM sensor_readings WHERE ts >= ? AND ts < ? AND (temp_c IS NOT NULL OR humidity_pct IS NOT NULL) "
        "GROUP BY addr, m", (start, upto))
    set_setting(conn, "downsample_upto", upto)
    return cur.rowcount


def retention(conn: sqlite3.Connection, now: int, raw_days: int, device_days: int = 14,
              forget: Callable[[Iterable[str]], None] | None = None) -> dict:
    """Delete raw rows older than `raw_days`, events and collar checks older than EVENT_DAYS, and BLE devices
    (phones, cars, ... passing by) not heard for `device_days`. Named dogs' collars and sensors are kept.
    `forget(addrs)` is told which devices went, so caches (Ingest.forget_devices) can drop them too."""
    cut = now - raw_days * DAY
    out = {
        "sightings_raw": conn.execute("DELETE FROM sightings_raw WHERE ts < ?", (cut,)).rowcount,
        "sensor_readings": conn.execute("DELETE FROM sensor_readings WHERE ts < ?", (cut,)).rowcount,
        "positions": conn.execute("DELETE FROM positions WHERE ts < ?", (cut,)).rowcount,
        "events": conn.execute("DELETE FROM events WHERE ts < ?", (now - EVENT_DAYS * DAY,)).rowcount,
        "gatt_jobs": conn.execute("DELETE FROM gatt_jobs WHERE requested < ?", (now - EVENT_DAYS * DAY,)).rowcount,
    }
    gone = [r["addr"] for r in conn.execute(
        "SELECT addr FROM ble_devices WHERE last_seen < ? AND addr NOT IN (SELECT addr FROM dogs) "
        "AND addr NOT IN (SELECT addr FROM sensors)", (now - device_days * DAY,))]
    for addr in gone:
        conn.execute("DELETE FROM ble_device_nodes WHERE addr=?", (addr,))
        conn.execute("DELETE FROM ble_devices WHERE addr=?", (addr,))
    out["ble_devices"] = len(gone)
    if gone and forget:
        forget(gone)
    if any(out.values()):
        log.info("retention: %s", out)
    return out

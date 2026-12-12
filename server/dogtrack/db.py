"""SQLite storage. One connection, WAL mode, used from the asyncio thread only."""
from __future__ import annotations

import json
import logging
import os
import sqlite3

log = logging.getLogger("dogtrack.db")

SCHEMA_VERSION = 7

SCHEMA = """
CREATE TABLE IF NOT EXISTS nodes (
    id            TEXT PRIMARY KEY,          -- blegw-d4e5f6
    name          TEXT,
    ip            TEXT,
    fw            TEXT,
    cfg_version   INTEGER,
    state         TEXT,                      -- online / sleeping / stale / offline
    boot          TEXT,                      -- last reset reason
    first_seen    INTEGER,
    last_seen     INTEGER,                   -- any message (epoch ms)
    state_since   INTEGER,
    telemetry     TEXT,                      -- last telemetry JSON
    adv_seq       INTEGER,
    adv_batches   INTEGER NOT NULL DEFAULT 0,
    adv_lost      INTEGER NOT NULL DEFAULT 0,  -- batches missing from the seq sequence
    samples       INTEGER NOT NULL DEFAULT 0,
    rssi_offset_db REAL NOT NULL DEFAULT 0,
    x REAL, y REAL, floor TEXT,
    power         TEXT,                      -- last power report JSON (telemetry or sleep notice), fw 0.5+
    power_mode    TEXT,                      -- off / full / eco / night / survival
    sleep_until   INTEGER,                   -- when a sleeping node should be back (server clock, epoch ms)
    stay_awake_min INTEGER,                  -- queued stay_awake for the node's next wake (0 = cancel)
    stay_awake_req INTEGER                   -- when it was queued
);

CREATE TABLE IF NOT EXISTS ble_devices (
    addr          TEXT PRIMARY KEY,
    addr_type     TEXT,
    name          TEXT,
    profile       TEXT,
    first_seen    INTEGER,
    last_seen     INTEGER,
    payload       TEXT,                      -- last raw advert (hex)
    payload_hash  TEXT,
    decoded       TEXT,                      -- last profile decode (JSON)
    attributes    TEXT NOT NULL DEFAULT '{}' -- battery, firmware, ... (JSON)
);

-- Who hears what, kept current: one row per (device, node).
CREATE TABLE IF NOT EXISTS ble_device_nodes (
    addr          TEXT NOT NULL,
    node_id       TEXT NOT NULL,
    last_rssi     INTEGER,
    rssi_avg      REAL,
    rssi_min      INTEGER,                   -- over the last census window
    rssi_max      INTEGER,
    rate_per_min  REAL,                      -- adverts heard per minute (last census window)
    last_seen     INTEGER,
    total         INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (addr, node_id)
);
CREATE INDEX IF NOT EXISTS ix_bdn_node ON ble_device_nodes(node_id);

-- Every advert from a positioning device (collars), per node. Retention: raw_retention_days.
CREATE TABLE IF NOT EXISTS sightings_raw (
    ts       INTEGER NOT NULL,
    node_id  TEXT NOT NULL,
    addr     TEXT NOT NULL,
    rssi     INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_sightings_addr_ts ON sightings_raw(addr, ts);
CREATE INDEX IF NOT EXISTS ix_sightings_ts ON sightings_raw(ts);

CREATE TABLE IF NOT EXISTS sensors (
    addr          TEXT PRIMARY KEY,
    name          TEXT,
    model         TEXT,
    location      TEXT,
    temp_c        REAL,
    humidity_pct  REAL,
    battery_pct   INTEGER,
    last_seen     INTEGER,
    rssi_best     INTEGER,
    node_best     TEXT,
    thresholds    TEXT NOT NULL DEFAULT '{}'
);

-- One row per sensor frame (de-duplicated across nodes). Retention: raw_retention_days.
CREATE TABLE IF NOT EXISTS sensor_readings (
    id            INTEGER PRIMARY KEY,
    ts            INTEGER NOT NULL,
    addr          TEXT NOT NULL,
    counter       INTEGER,
    object        INTEGER,
    temp_c        REAL,
    humidity_pct  REAL,
    battery_pct   INTEGER,
    rssi_best     INTEGER,
    node_best     TEXT,
    nodes         INTEGER NOT NULL DEFAULT 1   -- how many nodes heard this frame
);
CREATE INDEX IF NOT EXISTS ix_sr_addr_ts ON sensor_readings(addr, ts);

-- Long-term: 1-minute aggregates.
CREATE TABLE IF NOT EXISTS sensor_readings_1m (
    addr       TEXT NOT NULL,
    ts_minute  INTEGER NOT NULL,     -- epoch ms at the start of the minute
    n          INTEGER NOT NULL,
    temp_min REAL, temp_mean REAL, temp_max REAL,
    hum_min  REAL, hum_mean  REAL, hum_max  REAL,
    PRIMARY KEY (addr, ts_minute)
);

CREATE TABLE IF NOT EXISTS events (
    id        INTEGER PRIMARY KEY,
    ts        INTEGER NOT NULL,
    kind      TEXT NOT NULL,         -- node_online, node_offline, adv_gap, config_pushed, cmd_result, ...
    severity  TEXT NOT NULL,         -- info / warning / urgent
    node_id   TEXT,
    addr      TEXT,
    payload   TEXT
);
CREATE INDEX IF NOT EXISTS ix_events_ts ON events(ts);

-- The yard: one background image (plan, photo or satellite view). Node x/y and positions are fractions
-- of this image (0..1, x right, y down). width_m is the real width it shows, if known (for scale).
CREATE TABLE IF NOT EXISTS site (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    image       BLOB,
    image_type  TEXT,                    -- image/jpeg, image/png, image/webp
    width       INTEGER,                 -- pixels
    height      INTEGER,
    width_m     REAL,
    updated     INTEGER
);

-- Names for collars (one per dog).
CREATE TABLE IF NOT EXISTS dogs (
    addr  TEXT PRIMARY KEY,
    name  TEXT NOT NULL
);

-- Position estimates (see positioning.py), one row per collar every ESTIMATE_EVERY_S while heard.
CREATE TABLE IF NOT EXISTS positions (
    ts         INTEGER NOT NULL,
    addr       TEXT NOT NULL,
    x          REAL NOT NULL,
    y          REAL NOT NULL,
    nodes      INTEGER NOT NULL,         -- placed nodes that heard it in the window
    best_node  TEXT,
    best_rssi  REAL,
    method     TEXT,                     -- calibration / centroid
    PRIMARY KEY (addr, ts)
);
CREATE INDEX IF NOT EXISTS ix_positions_ts ON positions(ts);

-- Per-node secrets, kept apart from `nodes` so no listing can return them by accident.
-- api_token: the node's HTTP API access token (Bearer), set when the node was adopted (nodeadmin.py).
CREATE TABLE IF NOT EXISTS node_secrets (
    node_id     TEXT PRIMARY KEY,
    api_token   TEXT NOT NULL,
    adopted_at  INTEGER NOT NULL,
    host        TEXT,
    revoked_at  INTEGER                 -- broker account deleted (DELETE /nodes/{id}/access)
);

-- Calibration fingerprints (calibration.py): the collar was left at (x, y) from `started` to `ends`.
-- rssi: {node_id: {"median": dBm, "n": adverts}}; layout: gateway placement on the map at the time.
CREATE TABLE IF NOT EXISTS calib_points (
    id       INTEGER PRIMARY KEY,
    addr     TEXT NOT NULL,
    x        REAL NOT NULL,
    y        REAL NOT NULL,
    started  INTEGER NOT NULL,
    ends     INTEGER NOT NULL,
    status   TEXT NOT NULL,              -- recording / done / failed
    rssi     TEXT,
    layout   TEXT
);

-- Presence watch per named dog (presence.py): home / missing / walk.
CREATE TABLE IF NOT EXISTS dog_presence (
    addr        TEXT PRIMARY KEY,
    state       TEXT NOT NULL,
    since       INTEGER NOT NULL,
    notified    INTEGER,                 -- last missing alert or reminder
    reminders   INTEGER NOT NULL DEFAULT 0,
    walk_until  INTEGER,
    away_since  INTEGER                  -- when it was last heard before going quiet
);

-- GATT sessions the server asked a gateway to run (collars.py): one row per collar check.
CREATE TABLE IF NOT EXISTS gatt_jobs (
    id         TEXT PRIMARY KEY,         -- session id sent to the gateway
    addr       TEXT NOT NULL,
    node_id    TEXT,
    kind       TEXT,                     -- scheduled / manual
    requested  INTEGER NOT NULL,
    ended      INTEGER,
    status     TEXT NOT NULL,            -- sent / done / failed
    reason     TEXT,
    result     TEXT                      -- the gateway's result (JSON)
);
CREATE INDEX IF NOT EXISTS gatt_jobs_addr ON gatt_jobs(addr, requested);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


def connect(path: str) -> sqlite3.Connection:
    if path != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA)
    # columns added after a table was first created (CREATE TABLE IF NOT EXISTS won't add them)
    if "method" not in {r["name"] for r in conn.execute("PRAGMA table_info(positions)")}:
        conn.execute("ALTER TABLE positions ADD COLUMN method TEXT")
    have = {r["name"] for r in conn.execute("PRAGMA table_info(nodes)")}
    for col, typ in (("power", "TEXT"), ("power_mode", "TEXT"), ("sleep_until", "INTEGER"),
                     ("stay_awake_min", "INTEGER"), ("stay_awake_req", "INTEGER")):
        if col not in have:
            conn.execute(f"ALTER TABLE nodes ADD COLUMN {col} {typ}")
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    conn.execute("BEGIN")   # ingest writes go into a transaction committed periodically (see Ingest.flush)
    return conn


def rows(conn: sqlite3.Connection, sql: str, params=()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


# ---- the `settings` table: small key/value state and JSON configs edited from the page -------------

def get_setting(conn: sqlite3.Connection, key: str) -> str | None:
    r = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r["value"] if r else None


def set_setting(conn: sqlite3.Connection, key: str, value) -> None:
    conn.execute("INSERT INTO settings(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, None if value is None else str(value)))


def get_json_config(conn: sqlite3.Connection, key: str, defaults: dict) -> dict:
    """The JSON object stored under `key`, over `defaults`; keys not in `defaults` are ignored."""
    cfg = dict(defaults)
    raw = get_setting(conn, key)
    if raw:
        try:
            cfg.update({k: v for k, v in json.loads(raw).items() if k in defaults})
        except (ValueError, AttributeError):
            log.warning("ignoring a bad %s config", key)
    return cfg


def update_json_config(conn: sqlite3.Connection, key: str, defaults: dict, changes: dict) -> dict:
    cfg = get_json_config(conn, key, defaults)
    cfg.update({k: v for k, v in changes.items() if k in defaults})
    set_setting(conn, key, json.dumps(cfg))
    return cfg

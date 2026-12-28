# dogtrack server

The server half of Dog Tracking: it listens to ESP32 Bluetooth gateways ("blegw" nodes) over MQTT, keeps a
registry of every Bluetooth device they hear, places the dogs' collars on a map of the yard, and sends a
push notification to your phone when a dog may have left the yard.

It is a single Python process (FastAPI + SQLite + paho-mqtt) with two HTTP ports:

- the **full API** (`DOGTRACK_HTTP_PORT`, default 8080), used by the Dog Tracking page in
  [Cockpit](https://cockpit-project.org/). It has no login of its own and listens on 127.0.0.1 by default:
  Cockpit's bridge reaches it from the server itself, so Cockpit's login is the gate.
- a **read-only view** for anyone on the LAN (`DOGTRACK_PUBLIC_PORT`, default 8090): the same page in
  read-only mode plus the few GET endpoints it reads. Every write gets 405. Don't forward it to the internet.

How to deploy it with Docker Compose and Mosquitto is described in [deploy/README.md](deploy/README.md).

## What it does

| Part | |
|---|---|
| **MQTT ingest** (`ingest.py`) | Node registry (online, offline from the broker's last will, stale after 120 s of silence, asleep for solar nodes), lost-batch counting, events. |
| **BLE registry** | `ble_devices`: every device any gateway has heard (name, profile, last advert, decoded data). `ble_device_nodes`: per device and gateway, the last / average / min / max RSSI, adverts per minute and when last heard. Devices that aren't dogs or sensors are forgotten after `DOGTRACK_DEVICE_RETENTION_DAYS`. |
| **Device profiles** (`ble/profiles.py`) | `tractive_dog6` (a collar, matched by its 128-bit service UUID): every advert is kept as a sighting for positioning. `xiaomi_mibeacon`: FE95 temperature / humidity / battery frames, stored once per frame even when several gateways hear it, and downsampled to 1-minute means. Adding a device type means adding a profile. |
| **Node config** (`nodeconfig.py`) | The server owns the gateways' track rules and timing, built from the profiles and versioned by a content hash. A gateway reporting another version gets the desired config (retained). |
| **Positioning** (`positioning.py`, `calibration.py`) | Every 10 s, per collar: the median RSSI per gateway placed on the yard map, then a centroid weighted by 1/d² (log-distance path loss). After a calibration walk (the collar left at 4+ spots clicked on the map), a radio map interpolated from those fingerprints takes over; a leave-one-out check reports its typical error. |
| **Presence and alerts** (`presence.py`, `alerts.py`, `notify.py`) | For each named dog: `home` while heard; `missing` after 5 min of silence (urgent push, reminders, a "back" notice); `walk` mutes alerts until the dog is back (for a set time, or with no limit while it is away for days). Time when no gateway reports doesn't count (one "can't watch the dogs" alert instead). Gateways that sleep to save power hold a dog's alert until they have checked in once. Pushes go to an [ntfy](https://ntfy.sh) topic (public or self-hosted); every alert is also an event. |
| **Collar checks** (`collars.py`) | A short GATT connection to each named dog's collar through the gateway that hears it best, to read battery and firmware. One at a time, only while the dog is home, never while it is missing or on a walk. Low battery raises an alert. |
| **Gateway adoption** (`nodeadmin.py`, `brokeradmin.py`) | Finds gateways on `DOGTRACK_NODE_SUBNET` and adopts them: each gets its own broker account (Mosquitto dynamic security, only its own topics) and an access token for its HTTP API. |
| **Demo mode** (`demo.py`) | A simulated yard with three gateways and three dogs, no hardware or broker needed. |

Not built yet: zones (alerts are on silence, not position), acknowledging an alert from the phone, a
dead-man's switch for when the server itself is down.

## Run it locally

Python 3.10 or later.

```sh
cd server
python -m venv .venv
. .venv/bin/activate              # Windows: .venv\Scripts\activate
pip install -e ".[test]"

python -m dogtrack --demo         # or just: dogtrack --demo
```

Then open http://127.0.0.1:8090/ for the page (when run from a checkout, the page files are found in
`../cockpit`) and http://127.0.0.1:8080/docs for the API. Demo mode keeps its own database in the temp
directory, never connects to MQTT and never pushes alerts.

Against a real broker:

```sh
DOGTRACK_MQTT_HOST=192.168.1.10 DOGTRACK_DB=./dev.db DOGTRACK_HTTP_PORT=8081 DOGTRACK_PUSH_NODE_CONFIG=0 python -m dogtrack
```

Tests:

```sh
python -m pytest -q
```

## Settings

All settings are `DOGTRACK_*` environment variables (`dogtrack/settings.py`).

| Variable | Default | |
|---|---|---|
| `DOGTRACK_MQTT_HOST` | `localhost` | MQTT broker |
| `DOGTRACK_MQTT_PORT` | `1883` | |
| `DOGTRACK_MQTT_USER` | *(empty)* | The server's broker account. With one, the server is also the admin of Mosquitto's dynamic-security plugin and manages the gateways' accounts. |
| `DOGTRACK_MQTT_PASS` / `DOGTRACK_MQTT_PASS_FILE` | *(empty)* | Its password, or a file holding it (Docker secrets) |
| `DOGTRACK_NODE_MQTT_URI` | *(empty)* | Broker address given to gateways when they are adopted, e.g. `mqtt://192.168.1.10:1883`. Needed for adoption. |
| `DOGTRACK_NODE_SUBNET` | *(empty)* | Where "Find gateways" looks, e.g. `192.168.1.0/24` (at most a /22) |
| `DOGTRACK_DB` | `/data/dogtrack.db` | SQLite database (it also holds the gateways' access tokens: keep it private and back it up) |
| `DOGTRACK_HTTP_HOST` | `127.0.0.1` | Address of the full API. Keep it local: the API has no login. In a container use `0.0.0.0` and publish the port on the host's 127.0.0.1 only. |
| `DOGTRACK_HTTP_PORT` | `8080` | Full API |
| `DOGTRACK_ALLOWED_HOSTS` | `127.0.0.1,localhost,[::1]` | Host names the full API answers to (protection against DNS rebinding); other `Host` headers get 400. `*` turns the check off. |
| `DOGTRACK_PUBLIC_PORT` | `8090` | Read-only LAN view; `0` turns it off. |
| `DOGTRACK_PUBLIC_HOST` | same as `DOGTRACK_HTTP_HOST` | Address of the read-only view: set `0.0.0.0` to offer it to the LAN when running outside a container. |
| `DOGTRACK_WEB_DIR` | `../cockpit` in a checkout | Directory with the page files (`dogtrack/` and `public/`). Without it the read-only port serves only its API and logs a warning. |
| `DOGTRACK_RAW_RETENTION_DAYS` | `7` | Raw sightings, sensor readings and positions are deleted after this; events and collar checks after 90 days |
| `DOGTRACK_DEVICE_RETENTION_DAYS` | `14` | Bluetooth devices not heard for this long are forgotten (named dogs' collars and sensors are kept) |
| `DOGTRACK_PUSH_NODE_CONFIG` | `1` | `0` stops the server from pushing configs to the gateways (for a second, development copy) |
| `DOGTRACK_LOG_LEVEL` | `INFO` | |
| `DOGTRACK_DEMO` | `0` | `1` runs the simulated yard (same as `--demo`) |

Alert settings (ntfy server, topic, access token, timings) and collar-check settings are made on the page
and stored in the database.

## MQTT topics

All under `blegw/v1/<node id>/`, where the node id is `blegw-` plus six hex digits.

| Topic | Direction | |
|---|---|---|
| `status` | gateway → server, retained | `online` with firmware, address and config version; `sleeping` (with its wake time) before a solar gateway's deep sleep; `offline` as the broker's last will |
| `telemetry` | gateway → server | uptime, memory, Wi-Fi, scan statistics, battery / solar panel |
| `adv` | gateway → server | batches of adverts from tracked devices (collars, sensors), with a sequence number |
| `census` | gateway → server | every device heard in the last window, summarised |
| `cmd/result` | gateway → server | answers to commands |
| `gatt/evt` | gateway → server | result of a GATT session (collar check) |
| `config` | server → gateway, retained | track rules and timing |
| `cmd` | server → gateway | `resync`, `stay_awake`, ... |
| `gatt/req` | server → gateway | open a GATT session and run a short script |

With `DOGTRACK_MQTT_USER` set, the server also talks to `$CONTROL/dynamic-security/v1` to manage the
gateways' broker accounts.

## HTTP API

Everything is under `/api/v1`; the interactive documentation is at `/docs` on the full API's port. In short:
health and node status (`/health`, `/nodes`), the device registry (`/ble/devices`, `/sightings`), sensors,
events, the yard map (`/site`, `/site/image`, node placement with `PATCH /nodes/{id}`), dogs and positions
(`/dogs`, `/positions`), walks and collar checks, alert settings (`/alerts`; the ntfy token is write-only),
calibration (`/calibration`), and gateway adoption (`/gateways/scan`, `/gateways/adopt`,
`/nodes/{id}/token`, `/nodes/{id}/access`; `DELETE /nodes/{id}` takes a revoked gateway off the list).

Requests that change something (`POST`, `PUT`, `PATCH`, `DELETE`) must carry either
`Content-Type: application/json` or an `X-Requested-With` header (any value); others get 403. This keeps a
web page in someone's browser from sending them.

The read-only port passes through only `GET` on `/health`, `/nodes`, `/site`, `/site/image`, `/dogs`,
`/positions` and `/events`.

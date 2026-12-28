# How it works

```
 dog collars (BLE adverts)
        │  ~1 advert every 1.6 s each
        ▼
 ┌──────────────┐  ┌──────────────┐  ┌──────────────┐
 │ BLE gateway  │  │ BLE gateway  │  │ BLE gateway  │   ESP32, firmware/blegw
 │ (mains)      │  │ (mains)      │  │ (solar)      │   passive scan, filter, batch
 └──────┬───────┘  └──────┬───────┘  └──────┬───────┘
        │ MQTT over Wi-Fi (one broker account per gateway)
        ▼
 ┌─────────────────────────────────────────────────┐
 │ Mosquitto ── dogtrack server (Python, SQLite)    │   server/
 │   ingest → positions → presence → alerts ──────────────► ntfy → phones
 │   gateway admin (adopt, config, OTA, sleep)      │
 │   REST API                                       │
 └──────────┬──────────────────────────┬───────────┘
            │ full API (localhost)     │ read-only page + GET API (LAN)
            ▼                          ▼
   page in Cockpit (editable)    the same page, read-only   cockpit/
```

## Gateways (firmware/blegw)

Each gateway is a plain ESP32 that scans BLE continuously and does two jobs:

- **Track tier.** Adverts that match the server's *track rules* (for example "has the Tractive service UUID") are
  queued with their RSSI and a millisecond offset, and sent as a batch every couple of seconds on
  `blegw/v1/<node>/adv`. Each batch has a sequence number, so the server can count lost batches.
- **Census tier.** Every 15 s, a summary of every other device it heard (count, RSSI min/avg/max), on
  `blegw/v1/<node>/census`. This feeds the device registry and helps with placing gateways.

It also publishes a retained `status` (online / sleeping, with an MQTT last will of offline), `telemetry` every 30 s
(heap, Wi-Fi signal, scan counters, battery and panel voltages on a solar node), and results of commands. The server
owns the track rules and timing and pushes them as a retained `config`. A gateway can also run short **GATT
sessions** on request (`gatt/req` → `gatt/evt`), which the server uses to read each collar's battery level about once
an hour.

Gateways have a small HTTP API and setup page of their own (Wi-Fi setup through a temporary access point, status,
config, OTA updates) protected by a per-node token that the server sets when it **adopts** the node.

A gateway on a solar panel and an 18650 cell can sleep to save power: see [solar-gateway.md](solar-gateway.md).

## Server (server/)

- **Ingest** writes every collar sighting (`sightings_raw`), keeps the device registry (`ble_devices`, and per
  gateway RSSI statistics in `ble_device_nodes`), tracks each gateway's state (online, sleeping, stale, offline)
  and decodes known device types through **profiles** (`ble/profiles.py`: Tractive collars, Xiaomi
  temperature/humidity sensors). Adding a device type means adding a profile.
- **Positions.** Every 10 s, for each collar, the median RSSI per gateway over the last 10 s is turned into a
  position on the yard image. Without calibration it's a weighted centroid of the gateways that heard it (weights
  from a log-distance path-loss model), so the estimate always lies between the gateways. With a **calibration
  walk** (leave the collar at marked spots for a minute each), a radio map of fingerprints takes over and gives
  much better positions.
- **Presence.** Every 5 s, each named dog is `home`, `missing` or on a `walk` (muted, for a set time or until it's back). A dog no gateway has heard for
  5 minutes (configurable) raises "may have left the yard", with reminders, and "is back" when it's heard again.
  Sleeping solar gateways are taken into account: while one is asleep and due back soon, the alert is held until it
  has had one check-in to hear the dog, and as soon as a dog is *suspected* missing every sleeping gateway is asked
  to stay awake, so the alert is neither false nor late.
- **Gateway alerts.** A gateway that stops reporting for 2 minutes raises its own alert. A sleeping one is only
  missing once it is overdue for its announced wake-up. Time when *no* gateway is reporting doesn't count towards a
  dog's silence: the server says it can't watch the dogs instead.
- **Collar checks.** Once an hour, through the gateway that hears the collar best, and only while the dog is home,
  a short GATT connection reads the collar's battery (a connection silences the collar for every gateway for a few
  seconds, so the scheduler is careful). Low battery raises an alert.
- **Notifications** go to an [ntfy](https://ntfy.sh) topic (ntfy.sh or self-hosted), which phones subscribe to.
- **Gateway admin.** Find gateways on the LAN, adopt them (the server gives each one its own MQTT account and API
  token), rename and place them on the map, keep a sleeping one awake (e.g. for an update).

Everything is stored in one SQLite database; raw sightings are kept for 7 days (configurable).

## The page (cockpit/)

Plain HTML, CSS and JavaScript with no build step. It runs as a page inside the Cockpit web console, which provides
login and a bridge to the server's API on localhost, and is also served read-only to the LAN by the server itself.
Tabs: **Overview** (yard map with gateways, dogs and a heatmap; collars; recent events), **Nodes** (find, adopt
and manage gateways), **Alerts** (ntfy setup, collar checks, recent alerts) and **Events**.

## Why BLE and not GPS?

The collars in this project are GPS trackers already, but their GPS fixes come through the maker's cloud every few
minutes at best. Inside the yard, the collars' own Bluetooth adverts are heard every couple of seconds by gateways a
few metres away, with no cloud and no extra hardware on the dog. That makes "is the dog still in the yard?" a fast,
local question. See [tractive-collar-ble.md](tractive-collar-ble.md) for what the collar advertises.

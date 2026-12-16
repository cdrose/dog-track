# blegw: generic BLE gateway firmware for the ESP32

`blegw` turns an ESP32 board into a **generic Bluetooth Low Energy gateway** on your Wi-Fi network. A node:

- passively hears every BLE advertisement nearby and keeps a table of devices (RSSI statistics, last payload);
- reports to a server over **MQTT**: adverts that match configurable *track rules* (batched every few hundred ms), a periodic *census* of everything heard, and telemetry;
- on request, opens a short **GATT client session** to one device (connect, read a few characteristics, disconnect);
- serves a **status page and a JSON API** over HTTP, takes **OTA updates** with automatic rollback, and announces itself over **mDNS**;
- optionally runs off a **solar panel and a battery**, deep-sleeping at night, on a low battery, or (eco mode) between short daytime check-ins.

The firmware knows nothing about any particular device: what to track and what the data means is decided by the server. It was written for a dog-tracking system (the dogtrack server, in `server/` of this repository, adopts nodes, pushes track rules and interprets the data), but any MQTT consumer can drive it.

## Hardware

- **Any classic ESP32 board with 4 MB of flash** (ESP32-WROOM-32 / ESP32-DevKitC style dev boards). **ESP32-C3 boards with 4 MB of flash** also work, with their own build (`-e esp32c3`). Wi-Fi setup, BLE scanning, GATT sessions, MQTT and OTA updates are tested on one; the solar/battery features are not. Other variants (S2, S3, C6, ...) are not targeted. The partition table ([partitions.csv](partitions.csv)) has two 1.875 MB OTA slots and a 64 KB coredump area, with no factory app.
- Mains-powered nodes need nothing else: a USB supply is enough.
- **Solar build** (optional): an ESP32 board powered from an 18650 Li-ion cell through a TP4056 charger module fed by a small solar panel, plus two resistor dividers into ADC1 pins: the **battery** into **GPIO35** (two equal resistors, e.g. 1 MΩ over 1 MΩ, ratio ~2.0) and the **panel** into **GPIO34** (e.g. 1 MΩ over 330 kΩ, ratio ~4.03). Only ADC1 pins (GPIO32–39) work: ADC2 can't be read while Wi-Fi is on. See [Solar/battery power](#solarbattery-power).

## Build and flash

The supported build uses **PlatformIO** with `espressif32@6.9.0` (ESP-IDF 5.3.1). Dependencies (the `espressif/mdns` component, pinned in [dependencies.lock](dependencies.lock)) are fetched on the first build.

```sh
pio run -e esp32dev                                      # build: .pio/build/esp32dev/firmware.bin
pio run -e esp32dev -t upload --upload-port COMx         # flash over USB (Linux: /dev/ttyUSB0)
pio device monitor -p COMx                               # serial log, 115200 baud
```

The first build takes a few minutes; later builds are incremental.

**The project path must not contain spaces**: ESP-IDF refuses to build from such a path. If your checkout lives under one, point a link without spaces at this folder and build through it with `-d`:

```powershell
# Windows (no admin rights needed for a junction)
New-Item -ItemType Junction -Path C:\src\blegw -Target "C:\path with spaces\firmware\blegw"
pio run -d C:\src\blegw -e esp32dev
```
```sh
# Linux / macOS
ln -s "/path with spaces/firmware/blegw" ~/blegw && pio run -d ~/blegw -e esp32dev
```

**Local PlatformIO overrides** go in `platformio_local.ini` next to `platformio.ini` (loaded through `extra_configs`, ignored by git, optional). For example, to keep the build workspace outside the project:

```ini
[platformio]
workspace_dir = ${sysenv.USERPROFILE}/.pio-ws/blegw     ; images then land in <workspace_dir>/build/<env>/
```

**Plain ESP-IDF** (5.3): the top-level `CMakeLists.txt` adds `src/` as a component when PlatformIO isn't the one building, so `idf.py set-target esp32`, `idf.py build` and `idf.py -p COMx flash monitor` should work from this folder (same no-spaces rule). PlatformIO is the build that is routinely tested.

The build settings come from [sdkconfig.defaults](sdkconfig.defaults) (NimBLE observer + central, rollback, coredump, coexistence, brownout level). The full `sdkconfig.<env>` files are generated from it on the first build and are not kept in version control.

## First setup

A freshly flashed node has no Wi-Fi credentials, so it starts its own setup access point. It also brings that AP up alongside its station connection whenever it has been off the network for 90 s.

1. The node starts an **open** access point named after itself, e.g. `blegw-a1b2c3` (the last three bytes of its MAC).
2. Join that network from a phone or laptop and open **http://192.168.4.1/**.
3. In **Wi-Fi setup**, press *Scan networks*, pick your network, enter the password and press *Save & reboot*.
4. The node joins your LAN. Find it at **http://blegw-a1b2c3.local/** (mDNS) or by the IP address in the serial log or your router's DHCP list.

With a password stored, the node only joins the network with **WPA2-PSK or better**, so a look-alike open network can't capture it. A network saved without a password is joined open.

The credentials live in the node's NVS partition, not in the firmware. OTA updates and normal USB flashing (`-t upload`) don't touch NVS, so **a node keeps its Wi-Fi and configuration across firmware updates**. Only a full chip erase (`pio run -t erase`) clears them. To move a node to another network use the Wi-Fi setup form or `POST /api/v1/wifi`.

## Adoption by the server

A new node is **unadopted**: its HTTP API is open (anyone on the LAN can use it) and it has no broker login. The server adopts it with one call:

```
POST /api/v1/claim  {"token": "<32-128 printable characters>", "mqtt": {"uri": "mqtt://192.168.1.10:1883", "user": "blegw-a1b2c3", "pass": "..."}}
```

- The node stores the **SHA-256 of the token** (not the token) and from then on every `/api/v1` call except `GET /api/v1/info` needs `Authorization: Bearer <token>`.
- The `mqtt` part sets the node's own broker account. The dogtrack server creates one account per node, limited by ACL to `blegw/v1/<node id>/#`.
- **Claim window:** an unadopted node accepts a claim only during the **first 30 minutes after boot**; after that it answers 403. Power-cycle (or reset) it to reopen the window. This keeps a forgotten unadopted node from being taken over later.
- An adopted node can be **re-keyed** at any time by a claim that carries its current token.
- **Lost token** (e.g. the server's database is gone): hold the **BOOT button (GPIO0, or GPIO9 on a C3) for 10 s**. The node forgets the token and its MQTT login and reboots unadopted (Wi-Fi is kept); adopt it again.

The status page asks for the token when the API answers 401 (the server's gateway page shows it) and keeps it in that browser's local storage.

## HTTP API

All endpoints except `/` and `/api/v1/info` need the access token once the node is adopted. Errors are `{"ok": false, "error": "..."}` with a 4xx/5xx status.

| Method | Path | Notes |
|---|---|---|
| GET | `/` | Status page (embedded in the image) |
| GET | `/api/v1/info` | Always open: node id, MAC, project, firmware version, `adopted` |
| POST | `/api/v1/claim` | `{"token","mqtt":{"uri","user","pass"}}`: adopt or re-key (see above) |
| GET | `/api/v1/status` | Node id, firmware, chip, memory, Wi-Fi, BLE, MQTT (broker URI without credentials or query), time, power |
| GET | `/api/v1/devices?max_age=300` | Devices heard in the last *n* s (`0` = all): mac, addr_type, name, rssi, rssi_avg, rssi_max, count, age_ms, seen_s, adv_type, tracked, adv (hex) |
| GET | `/api/v1/wifi/scan` | Nearby networks (blocks ~3 s) |
| POST | `/api/v1/wifi` | `{"ssid","password"}`: store the credentials and reboot |
| POST | `/api/v1/reboot` | |
| GET | `/api/v1/config` | Current config (MQTT password shown as `***`) |
| PUT / POST | `/api/v1/config` | Merge keys into the config (see [Configuration](#configuration)); returns the new config |
| POST | `/api/v1/gatt` | Run a GATT session and return its result (see [GATT sessions](#gatt-sessions)). **Blocks the HTTP server** for the whole session (up to its TTL, at most 60 s): the node answers no other HTTP request meanwhile |
| GET | `/api/v1/ota` | Running, boot and next slot; version in the other slot; OTA status |
| POST | `/api/v1/ota` | Raw image as the body. Optional `?sha256=<hex>` or header `X-SHA256: <hex>`; `?force=1` skips the project-name check |
| POST | `/api/v1/ota/url` | `{"url":"http(s)://...","sha256":"<hex, optional>"}`: the node downloads and installs the image |
| GET | `/api/v1/power` | Battery and panel voltage, power mode, why it isn't sleeping |
| POST | `/api/v1/power` | `{"stay_awake_min": N}`: hold off deep sleep for N minutes (max 720; 0 cancels) |
| GET | `/api/v1/adc` | Diagnostic: raw value and calibrated mV on every ADC1 pin (GPIO32–39; GPIO1–4 on a C3), to find the wiring and any on-board divider. Raw 4095 = above range (~3.1 V); calibration is rough above ~2.45 V. Don't use it on a board that drives GPIO32–39 as digital pins |

mDNS: the node is `blegw-xxxxxx.local` and advertises `_http._tcp` and `_blegw._tcp` (TXT `id`, `fw`, `api`).

## MQTT

All topics are under `blegw/v1/<node id>/`. The client id is the node id. Only plain `mqtt://` is supported (see [Security](#security-model-and-limits)).

| Topic | Direction | Content |
|---|---|---|
| `status` | node → server, retained | `{"state":"online","fw","ip","name","cfg","sessions","gatt":1,"boot","api","power"}`. Last will `{"state":"offline"}`. Before a deep sleep: `{"state":"sleeping","mode","until","sleep_s","batt_v","panel_v","wakes"}` |
| `telemetry` | node → server | Every `telemetry_s`: uptime, heap, Wi-Fi RSSI, advert rates, counters, scan timing, GATT stats, power, config version |
| `adv` | node → server | Track tier, every `batch_ms`: `{"seq","t0","synced","gatt","s":[{"a":"C0:FF:EE:00:00:01","r":-67,"dt":12,"t":"random","h":"<hash>","p":"<hex payload>"}]}`. `t`/`h`/`p` only when the payload changed (or after a resync). `seq` carries on across deep sleep |
| `census` | node → server | Every `census_s`, in parts of 25: every device heard since the last census, strongest first, at most `census_max` |
| `config` | server → node, retained | Desired config (track rules, timing, `version`). Applied and saved; the server's copy can't change local-only keys |
| `cmd` | server → node | `{"id":"x","op":"...","args":{}}`, ops below |
| `cmd/result` | node → server | `{"id","ok","error"?,...}`. Also reports a rejected `config` (`"id":"config"`), and incoming messages that were too large (`"error":"message too large ..."`, `"source"` = the topic) or had to be dropped |
| `gatt/req` | server → node | GATT session request |
| `gatt/evt` | node → server | Its result |

Commands: `reboot`; `census` (send one now); `resync` (resend every payload once); `get_config` (result carries `"config"`); `stay_awake` (`args.minutes`, default 30, max 720, 0 cancels); `ota` (`args.url`, optional `args.sha256`). Incoming messages are limited to 8191 bytes.

Payloads are sent only when they change; any reconnect to the broker, or `resync`, makes the node resend every payload once. Nothing is buffered while the broker is unreachable.

Watch a node with any MQTT client, e.g. `mosquitto_sub -h 192.168.1.10 -u <user> -P <pass> -t 'blegw/v1/#' -v`.

## Configuration

One JSON document, stored in NVS (survives reboots and OTA). Change it with `PUT /api/v1/config` (keys are merged; unknown keys are ignored; one bad value rejects the whole update), the status page, or the retained MQTT `config` topic. The stored JSON must fit in 3999 bytes (the NVS string limit): a change that would make it larger is rejected, as is one that can't be written to flash; either way the previous config stays in force.

| Key | Default | Notes |
|---|---|---|
| `name` | `""` | Local only. Up to 31 characters: letters, digits, space, `_` `.` `-` |
| `mqtt.uri` | `""` | Local only. `mqtt://host:port`; empty = MQTT off. `mqtts://` is refused (no TLS) |
| `mqtt.user`, `mqtt.pass` | `""` | Local only. Normally set by the claim. `"***"` (what the API shows) leaves the password unchanged |
| `ntp` | `pool.ntp.org` | Local only. SNTP server; reports carry epoch ms and `"synced": false` until it answers |
| `power` | all off | Local only, see [Solar/battery power](#solarbattery-power) |
| `version` | `0` | Config version, echoed in `status` (`cfg`) so the server can tell its config was applied |
| `batch_ms` | `300` | Track-tier batching, 50–5000 |
| `census_s` | `15` | Census period, 0 (off)–3600 |
| `census_max` | `128` | Devices per census, 1–1000; values above 128 (the device table size) are treated as 128 |
| `telemetry_s` | `30` | 5–3600 |
| `scan.interval_ms`, `scan.window_ms` | `50`, `30` | Passive scan timing, 10–10000, window ≤ interval |
| `track` | `[]` | Up to 16 rules (replaces the whole list) |

Example: `{"mqtt":{"uri":"mqtt://192.168.1.10:1883"},"name":"lounge"}` or `{"track":[{"uuid":"20130001-0719-4b6e-be5d-158ab92fa5a4","report":"all"}]}`.

### Track rules

Each rule ANDs whichever criteria it sets (at least one of `addr`, `name`, `uuid`, `svc_data_uuid`, `mfg`):

| Key | Matches |
|---|---|
| `addr` | Exact address, e.g. `"C0:FF:EE:00:00:01"` |
| `name` | Advertised name, exact, or prefix with a trailing `*` |
| `uuid` | A 16- or 128-bit service UUID in the advert's UUID lists |
| `svc_data_uuid` + optional `data_match {offset, hex}` | 16-bit service data (offset counts from just after the UUID), e.g. Xiaomi sensors: `{"svc_data_uuid":"fe95","data_match":{"offset":2,"hex":"aa01"},"report":"changes"}` |
| `mfg` | Manufacturer company id, e.g. `"004c"` |
| `min_rssi` | Drops weaker adverts |
| `report` | `all` (every advert: positioning) or `changes` (only payload changes: sensor data) |

The status page has an *Add an example rule* button that adds a rule for a Tractive GPS collar (by its service UUID); edit it for your own devices.

### GATT sessions

Request (MQTT `gatt/req` or `POST /api/v1/gatt`):

```json
{"session": "b7e1", "ttl_s": 12, "connect_ms": 6000,
 "target": {"addr": "C0:FF:EE:00:00:02", "type": "random"},
 "script": [{"op": "read", "chr": "2a19"}, {"op": "read", "chr": "2a26"}, {"op": "wait", "ms": 500}]}
```

Steps: `read` (`chr`: a 16-bit or 128-bit UUID; ATT Read By Type over the whole handle range, up to 64 bytes kept) and `wait` (`ms`, holds the link). `connect`/`disconnect` steps are accepted and ignored: every session connects first and disconnects last. At most 8 steps; `ttl_s` 2–60 (default 15), `connect_ms` 500–TTL (default 5000). One session at a time; a request is refused unless the target was heard in the last 30 s. The scan pauses only while connecting, and adv batches carry `"gatt": true` during a session. No writes, no pairing. The node never connects on its own.

Result (MQTT `gatt/evt` or the HTTP response):

```json
{"results": [{"op": "read", "chr": "2a19", "ok": true, "value": "3D"},
             {"op": "read", "chr": "2a26", "ok": true, "value": "3031322E..."},
             {"op": "rssi", "ok": true, "value": -71}],
 "session": "b7e1", "addr": "C0:FF:EE:00:00:02", "ok": true, "reason": "done", "t": 1796360114729,
 "connect_ms": 640, "duration_ms": 1210, "mtu": 185}
```

`reason`: `done`, `busy`, `bad_request` (with `error`), `not_ready`, `not_heard`, `connect_failed`, `timeout`, `disconnected`. A failed read has `"ok": false, "error": <NimBLE code>`. Many peripherals stop advertising while connected, so a session hides the device from every gateway for its length plus a few seconds; the server decides when that's acceptable.

## Solar/battery power

For a node that runs off a solar panel and a battery (see [Hardware](#hardware)). **Off by default:** with no pins configured the node never sleeps and its reports carry `"power":{"mode":"off"}`.

| Mode | When | What the node does |
|---|---|---|
| `full` | Panel above `light_v` (or no panel input fitted), eco off | Normal: scans and reports all the time |
| `eco` | `eco` on, daytime, valid battery reading | Deep sleep; wakes every `eco_wake_min`, stays up `awake_s` to scan and report, sleeps again. Runs `full` instead while the panel is above `eco_full_panel_v` (and `light_v`) **and** the battery is at least `eco_full_v` (charged: spare power would be wasted), until the battery drops 0.1 V or the panel 0.5 V below those |
| `night` | Panel below `dark_v` for 5 min (at once on a wake from a night or eco sleep) | Deep sleep; wakes every `night_wake_min`, stays up `awake_s`, sleeps again |
| `survival` | Battery below `low_v`, day or night, until it's back above `ok_v` | Deep sleep; wakes every `survival_wake_min` |

Between `dark_v` and `light_v` (dawn, dusk) the mode doesn't change. With `sleep` on, on a sleep wake or after a brownout, watchdog or panic reset, with the battery below `crit_v`, the node goes straight back to sleep before Wi-Fi or Bluetooth start (a power-on or software restart always comes up, so the node stays reachable after an update).

A wake is a normal boot (reset reason `deep_sleep`): Wi-Fi, MQTT and the scan start again. On a sleep-cycle wake the node sleeps again once it has been up `awake_s` and connected to the broker for 15 s, or after 2 minutes if the broker can't be reached. Wakes keep a steady period.

**Before sleeping** it stops the scan (so no advert batches queue up ahead of the notice on a weak link), publishes the retained `sleeping` status and disconnects cleanly, so the broker doesn't send the `offline` last will.

**Sleep is held off** (`power.hold` says why) when: `power.sleep` is false (`sleep_disabled`); for 10 minutes after any boot that isn't a sleep wake (`boot`: power-on, reset, OTA, so the node can always be reached after you touch it); during a stay-awake (`stay_awake`); while an OTA is downloading or waiting to be confirmed (`ota`); during a GATT session (`gatt`); while the Wi-Fi setup AP is up (`setup_ap`); and until the wake's reporting is done (`awake`, `reporting`).

**Stay awake** (e.g. to update a node at night): MQTT `cmd` `{"id":"x","op":"stay_awake","args":{"minutes":60}}` or `POST /api/v1/power {"stay_awake_min":60}`. A sleeping node hears neither, so send it when its status turns `online`.

Config (`PUT /api/v1/config`; local only, the MQTT config topic can't change it). Defaults shown; pins `0` = not fitted:

```json
{"power": {"batt":  {"pin": 0, "ratio": 2.0},
           "panel": {"pin": 0, "ratio": 4.03, "dark_v": 1.0, "light_v": 3.0},
           "sleep": false, "low_v": 3.45, "ok_v": 3.7, "crit_v": 3.3,
           "night_wake_min": 15, "survival_wake_min": 60, "awake_s": 40,
           "eco": false, "eco_wake_min": 5, "eco_full_v": 4.15, "eco_full_panel_v": 6.0}}
```

| Key | Range | Meaning |
|---|---|---|
| `batt.pin`, `panel.pin` | 0 or 32–39 (C3: 0 or 1–4) | ADC1 GPIO of the divider (e.g. 35 and 34 on the solar build) |
| `batt.ratio`, `panel.ratio` | 1–20 | Divider input volts per pin volt: 2.0 for 1 MΩ over 1 MΩ, 4.03 for 1 MΩ over 330 kΩ |
| `panel.dark_v`, `panel.light_v` | 0–30 V | Night below `dark_v`, day above `light_v` (`dark_v < light_v`) |
| `sleep` | bool | Allow deep sleep (eco, night, survival). Needs a battery pin. `false` = monitor only |
| `low_v`, `ok_v`, `crit_v` | 2.5–15 V | Survival below `low_v` until above `ok_v`; no radio below `crit_v` (`crit_v < low_v < ok_v`) |
| `night_wake_min` | 1–240 | Night wake period |
| `survival_wake_min` | 5–720 | Survival wake period |
| `awake_s` | 20–600 | Time up per wake |
| `eco` | bool | Use eco instead of full in daytime |
| `eco_wake_min` | 2–60 | Eco wake period |
| `eco_full_v` | 0, or above `ok_v` (max 15) | Battery level from which eco runs full in strong sun; 0 = never |
| `eco_full_panel_v` | 0–30 V | Panel level that counts as strong sun for that |

Readings are 16 samples averaged every 10 s through the chip's line-fitting calibration. Commissioning: set the pins with `sleep` false, compare the voltages in `/api/v1/power` with a multimeter and adjust `ratio`, then turn `sleep` (and, if wanted, `eco`) on.

Reports: `power` appears in the `status` message, `telemetry` and `GET /api/v1/status`:

```json
"power": {"mode": "night", "hold": "awake", "sleep": true, "batt_v": 3.95, "panel_v": 0.2,
          "wakes": 12, "slept_s": 10380, "stay_awake_s": 0}
```

The mode logic has a host test, [host_test/power](host_test/power/): power.c compiled with gcc and the ESP-IDF calls stubbed, 13 scenarios. Run `sh host_test/power/run.sh` on Linux, or under WSL on Windows (`wsl --exec sh "/mnt/c/<path>/firmware/blegw/host_test/power/run.sh"`); it prints `all passed`. It isn't part of the firmware build.

## Over-the-air updates

Bump `PROJECT_VER` in [CMakeLists.txt](CMakeLists.txt) so you can tell builds apart, build, then use any of these (add `Authorization: Bearer <token>` / set `BLEGW_TOKEN` for an adopted node):

- **Status page:** under *Firmware update*, choose `firmware.bin` and press *Upload & install*, or give a URL (and optionally its SHA-256) and press *Install from URL*.
- **PlatformIO:** `pio run -e esp32dev-ota -t upload --upload-port blegw-a1b2c3.local` (uses the script below).
- **Script:** `python scripts/ota_push.py <host> .pio/build/esp32dev/firmware.bin` uploads the image with its SHA-256, waits for the reboot and reports whether the new image was confirmed or rolled back.
- **curl:** `curl --data-binary @firmware.bin -H "X-SHA256: $(sha256sum firmware.bin | cut -d' ' -f1)" http://<host>/api/v1/ota`
- **Pull:** `POST /api/v1/ota/url {"url":"http://192.168.1.10:8000/fw/blegw-0.7.0.bin","sha256":"<hex>"}`, or the MQTT command `{"op":"ota","args":{"url":"...","sha256":"<hex>"}}`.

**Images are per chip:** send a C3 node the `esp32c3` image and a classic ESP32 the `esp32dev` one.

**Integrity:** `sha256` is the digest of the whole `.bin` file. When it is given, the node reads the written image back from flash and makes it the boot image only if the digest matches. Uploads are also checked to be ESP32 app images built as `blegw` (`?force=1` skips the name check). An `https://` pull verifies the server against the built-in CA bundle. **A plain `http://` pull without `sha256` trusts the network path completely: use that only on a trusted network.** Images are not signed.

**Rollback:** a new image boots "pending verify". It must reach Wi-Fi and serve HTTP within 2 minutes and, when a broker is configured, then connect to MQTT within another 2 minutes; otherwise it is marked invalid and the bootloader returns to the previous image.

## Security model and limits

- **Trust boundary is the LAN.** HTTP and MQTT are plain text (no TLS: with BLE and Wi-Fi running the ESP32 has too little free heap for a TLS session). Anyone who can watch the network can read the access token, MQTT credentials and all reports; anyone who can tamper with it can alter traffic, including OTA requests and their `sha256`.
- **Unadopted nodes are open** to anyone on the LAN, and the setup AP is open: set up and adopt a node promptly. The 30-minute claim window limits how long an unadopted node can be claimed after boot, but its other endpoints (config, Wi-Fi, OTA) stay open until it is adopted.
- **Adopted nodes** require the access token for every API call except `/api/v1/info`. Only the token's SHA-256 is stored. Changing Wi-Fi then needs the token too, even through the setup AP.
- **The broker** must refuse anonymous clients and restrict each node's account to its own topics (the dogtrack server sets this up). The node takes broker settings only from local configuration, never from MQTT.
- **Physical access is full access:** no secure boot or flash encryption is enabled; the BOOT button resets adoption; the serial port can reflash the node. Credentials (Wi-Fi password, MQTT password) are stored unencrypted in NVS.
- **OTA images are not signed**; see [Over-the-air updates](#over-the-air-updates) for the SHA-256 check and when it helps.
- `POST /api/v1/gatt` blocks the HTTP server for the length of a session.

## Version history

| Version | Changes |
|---|---|
| 0.7.1 | ESP32-C3 build; census and device list use far less memory (on a C3 they ran out: empty censuses, "out of memory" on `/api/v1/devices`) |
| 0.7.0 | Config: consistent snapshots across tasks; save failures and configs over the NVS limit are rejected (old config kept); `mqtts://` refused; node names restricted to `[A-Za-z0-9 _.-]`; `census_max` capped at the 128-entry device table. OTA: optional SHA-256 check for uploads and pulls; atomic busy flag. Security: claim only within 30 min of boot on an unadopted node; Wi-Fi requires WPA2-PSK or better when a password is stored; URLs logged or shown in `/status` without credentials or query. MQTT: one task does all publishing (client handle guarded); oversize or dropped incoming messages reported on `cmd/result`. Robustness: bounded JSON building, range checks, safe when Bluetooth fails to start. Build: portable PlatformIO config, `idf.py` support. Configs stored by earlier versions load unchanged (an invalid stored name is repaired, a stored `census_max` above 128 is capped, a stored `mqtts://` URI is kept but not connected) |
| 0.6 | Eco power mode; robustness fixes for deep sleep and low-battery resets |
| 0.5 | Solar/battery power management (night and survival deep sleep, stay-awake) |
| 0.4 | Scripted GATT client sessions |
| 0.3 | Adoption: access token, per-node MQTT login, BOOT-button reset |

**Upgrading a node from 0.6.x:** the stored config is kept. Note that a node whose stored Wi-Fi network is WPA (TKIP) or WEP only will no longer join it (WPA2-PSK minimum), and an unadopted node only accepts a claim in the first 30 minutes after boot.

## Layout

```
platformio.ini            envs: esp32dev (USB), esp32c3 (USB), esp32dev-ota (upload over Wi-Fi); optional platformio_local.ini
CMakeLists.txt            PROJECT_VER; adds src/ as a component for idf.py builds
sdkconfig.defaults        every non-default build setting (sdkconfig.<env> is generated from it)
partitions.csv            4 MB: NVS, two OTA slots, coredump
dependencies.lock         pinned ESP-IDF component versions (mdns)
src/CMakeLists.txt        the firmware component (sources, embedded status page)
src/idf_component.yml     component dependencies (espressif/mdns)
src/node.h                declarations shared between the modules
src/main.c                boot sequence, mDNS, SNTP, OTA health check, heartbeat log
src/config.c, config.h    configuration: JSON parse / validate / NVS storage, snapshots
src/wifi_mgr.c            Wi-Fi station + provisioning AP, network scan
src/ble_scan.c            NimBLE passive observer, device table, track rules, census
src/gatt.c                scripted GATT client sessions
src/mqtt_link.c           MQTT client, reporter task (track batches, census, telemetry, status), commands
src/web.c                 HTTP server: status page and JSON API
src/ota.c                 OTA by upload or URL, SHA-256 check, rollback confirmation
src/auth.c                adoption: access token, claim window, BOOT-button reset
src/power.c               battery/panel voltages, full / eco / night / survival modes, deep sleep
src/blegw_util.c, .h      shared helpers: hex/UUID/MAC parsing and formatting, JSON escaping, bounded appends, URL redaction
src/web/index.html        status page (embedded in the image)
scripts/ota_push.py       OTA helper used by the esp32dev-ota env (sends the image's SHA-256)
host_test/power/          host test of power.c: run.sh, test.c, inc/ (ESP-IDF stubs)
```

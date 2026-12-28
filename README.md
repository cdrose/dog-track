# dogtrack

**Know within minutes when a dog has left the yard, using the Bluetooth its collar already sends.**

dogtrack listens to the Bluetooth adverts of the dogs' GPS collars with a few cheap ESP32 gateways around the
property, works out where each dog is on a plan of the yard, and pushes an alert to the family's phones when a dog
goes quiet, long before the collar's own GPS would notice. It runs entirely on your own network: no cloud account,
no extra hardware on the dog.

![The Overview tab: the yard plan with the gateways, each dog's position and a heatmap of where the dogs spend their time](docs/images/overview.png)

<sub>All screenshots come from the built-in demo, with a made-up yard, gateways and dogs.</sub>

## What it does

- **Escape alerts.** A dog that no gateway has heard for 5 minutes (configurable) raises *"Biscuit may have left the
  yard"* on every subscribed phone through [ntfy](https://ntfy.sh), with reminders, and *"Biscuit is back"* when
  it's heard again. *Walk* and *Away* mute a dog while it's out with you or away for days.
- **Where are they now?** Positions on your own plan or aerial photo of the yard, from the signal strength at each
  gateway, with a heatmap of where each dog spends its time. A short calibration walk makes them much more accurate.
- **Collar health.** An hourly, careful battery check of each collar, with a low-battery alert.
- **Gateways that look after themselves.** Find and adopt new gateways from the page, name and place them on the
  map, update their firmware over the air. Each one gets its own MQTT account and API token, and an alert if it
  stops reporting.
- **Solar gateways.** A gateway at the far end of the yard can run from a small panel and an 18650 cell: it sleeps
  between short check-ins, and the server holds and re-checks alerts around those sleeps so they are neither false
  nor late. See [docs/solar-gateway.md](docs/solar-gateway.md).
- **A page for everyone.** The editable page runs inside the [Cockpit](https://cockpit-project.org/) web console,
  behind its login; the same page is served read-only to anyone on the LAN.

![The Nodes tab: adopted gateways with their state, access, solar power mode, firmware and signal](docs/images/nodes.png)
**Nodes**: find and adopt gateways; state, access tokens, solar power mode, firmware and radio health.

![The Alerts tab: ntfy server, topic and alert timings](docs/images/alerts.png)
**Alerts**: where notifications go and when; below it, phone setup, collar checks and recent alerts.

![The Events tab: power mode changes, a dog alert and its all-clear, a failed collar check, a gateway outage](docs/images/events.png)
**Events**: everything that happened, newest first.

<details><summary>Dark mode</summary>

![The Overview tab in dark mode](docs/images/overview-dark.png)
</details>

## How it fits together

```
collars ── BLE adverts ──► ESP32 gateways ── MQTT ──► Mosquitto ──► dogtrack server ──► ntfy ──► phones
                          (firmware/blegw)                         (server/, SQLite)
                                                                         │
                                                       page in Cockpit / read-only on the LAN (cockpit/)
```

| Folder | What's in it |
|---|---|
| [`firmware/blegw`](firmware/blegw) | ESP-IDF firmware for the ESP32 gateways: passive BLE scan with server-defined track rules, batches over MQTT, census of everything else nearby, on-demand GATT sessions, setup access point, token-protected HTTP API, OTA updates, solar power management. |
| [`server`](server) | Python 3.10+ service (FastAPI, paho-mqtt, SQLite): ingest, device profiles, positioning and calibration, presence and alerts, collar checks, gateway adoption and broker accounts, the REST API. Docker Compose stack in [`server/deploy`](server/deploy). |
| [`cockpit`](cockpit) | The page: plain HTML, CSS and JavaScript, no build step. |
| [`docs`](docs) | [How it works](docs/architecture.md), [the solar gateway](docs/solar-gateway.md), [what a Tractive collar advertises](docs/tractive-collar-ble.md). |
| [`tools`](tools) | Development helpers: a Windows BLE capture tool, an MQTT watcher, a LAN scanner for ESP32s. |

## Try it without any hardware

The server has a demo mode that simulates a yard with three gateways and three dogs (one of which slips out through
the gate now and then), feeding the normal pipeline, so positions, alerts and the page all behave as they would for
real:

```sh
git clone https://github.com/cdrose/dog-track.git && cd dog-track
cd server
python -m venv .venv && . .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e .
python -m dogtrack --demo
```

Then open **http://127.0.0.1:8090/** for the read-only page. For the full, editable page (adopting gateways,
editing the map, notification settings), run the page's development server in a second terminal, from the top of
the repository, and open the address it prints:

```sh
python cockpit/dev/serve.py --api http://127.0.0.1:8080
```

Demo alerts are recorded on the page but never pushed to phones.

## Building your own

**What you need**

- A Linux machine that's always on (home server, NAS, Raspberry Pi 4/5) with Docker, ideally with Cockpit.
- Two to four ESP32 boards (any classic ESP32 or ESP32-C3 dev board with 4 MB of flash; about US$5 each) with USB power, placed around the yard.
  Three or more around the area give useful positions; one is enough for "is the dog home?".
- Collars that advertise over Bluetooth. Tractive GPS collars work out of the box; other collars or BLE tags need a
  small device profile (`server/dogtrack/ble/profiles.py`).
- Optional: a 5–6 W solar panel, an 18650 cell and a TP4056 charger for a gateway away from mains power.

**Steps**

1. **Server:** follow [server/deploy/README.md](server/deploy/README.md) (`docker compose up`).
2. **Page:** install it into Cockpit as in [cockpit/README.md](cockpit/README.md), or use the read-only page on
   port 8090.
3. **Gateways:** build and flash [firmware/blegw](firmware/blegw/README.md), join each one to your Wi-Fi through
   its setup access point, then **Nodes → Find gateways → Adopt** on the page.
4. **Map:** upload a plan or aerial photo of the yard (Overview → Edit layout), place the gateways on it, and name
   the collars after the dogs.
5. **Phones:** install the ntfy app, subscribe to your topic, and set it under **Alerts**.
6. Optional: do a calibration walk for better positions.

If you use the Tractive app, turn off its Bluetooth ("Nearby devices") permission on the family's phones: while the
app is connected to a collar, the collar stops advertising and the gateways lose it. The app keeps working through
the cloud. Details in [docs/tractive-collar-ble.md](docs/tractive-collar-ble.md).

## Limitations

- It answers "is the dog still in range of the gateways?", which is a good proxy for "still in the yard" only when
  the gateways cover the yard and not much beyond. Expect to tune the alert time and gateway placement.
- Positions from signal strength are rough (metres, not centimetres), better with calibration.
- Security is designed for a home LAN: per-gateway broker accounts and API tokens, the full API on localhost behind
  Cockpit's login, a read-only page for the LAN. There is no TLS on MQTT, and firmware updates over plain HTTP should
  carry a SHA-256. Don't expose any of it to the internet.
- This is a hobby project, not a safety device. It is not affiliated with Tractive.

## Development

```sh
cd server && pip install -e .[test] && python -m pytest -q          # server tests
cd firmware/blegw && pio run -e esp32dev                            # firmware build (see its README)
sh firmware/blegw/host_test/power/run.sh                            # host-side tests of the power manager
```

## License

[MIT](LICENSE)

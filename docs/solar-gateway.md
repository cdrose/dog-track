# A solar-powered gateway

A gateway at the far end of the yard (a shed, a fence post) often has no mains power. The firmware can run one
from a small solar panel and a single 18650 Li-ion cell by sleeping when it can afford to, while the server keeps
the dog alerts honest around those sleeps.

## Hardware

```
 6–12 V panel ──► buck converter (5 V) ──► TP4056 charger + DW01 protection ──► 18650 cell ──► ESP32 board (3.3 V regulator)
       │                                                                          │
       └── 1 MΩ / 220 kΩ divider ──► GPIO34 (panel voltage)                       └── 2:1 divider ──► GPIO35 (battery)
```

- Any ESP32 dev board with a decent 3.3 V regulator. Remove or cut the board's power LED: in deep sleep it can use
  more than everything else together.
- Both voltages are read on ADC1 pins (ADC2 can't be used with Wi-Fi on). The divider ratios are configurable
  (`power.batt.ratio`, `power.panel.ratio`); calibrate them against a multimeter once.
- A 1 A TP4056 (R_PROG 1.2 kΩ) pulls a small panel below the buck converter's output in weak sun, and then
  charges at almost nothing. With a 5–6 W panel, 0.4–0.5 A (R_PROG 2.4–3 kΩ) charges more on cloudy days. A
  solar charger with input-voltage regulation (MPPT-like, e.g. CN3791) in place of the buck and TP4056 is better
  still.
- Mind the 3.3 V regulator's dropout: as the cell falls towards ~3.6 V, a buck regulator on the board may stop
  regulating and the ESP32 can hang rather than reset. The firmware's emergency threshold (`crit_v`) should sit
  above that point, and the brownout detector is enabled (≈2.8 V) so a real brownout resets cleanly.

## Power modes

The node picks a mode at every wake-up from its battery and panel voltages:

| Mode | When | What it does |
|---|---|---|
| **full** | Mains power, or (with `eco`) the cell is charged (≥ `eco_full_v`) and the panel is strong (≥ `eco_full_panel_v`) | Scans and reports continuously. |
| **eco** | Daytime on battery (`eco: true`) | Wakes every `eco_wake_min` (5) minutes, scans and reports for `awake_s` (40) seconds, then deep sleep. |
| **night** | Panel dark (below `light_v`) | The same cycle every `night_wake_min` minutes. |
| **survival** | Battery below `low_v` | Wakes hourly, briefly. Below `crit_v` at boot, it goes straight back to sleep with the radio off. |

Before sleeping, the node stops its scan and publishes a retained `sleeping` status with its mode, the time it will
be back and its voltages, and waits for the broker's acknowledgement. The server then shows it as asleep rather than
offline, and only raises "gateway offline" if it misses its wake-up. Switching between modes has hysteresis (0.1 V on
the battery, 0.5 V on the panel) so a passing cloud doesn't flip it back and forth.

Rough average current at 3.7 V (≈110 mA awake with Wi-Fi and BLE, ≈0.3 mA asleep):

| Mode | Average | Per 12 h |
|---|---|---|
| full | ~100 mA | ~1200 mAh |
| check-in every 2 min | ~37 mA | ~440 mAh |
| check-in every 5 min | ~15 mA | ~180 mAh |

A 3000 mAh cell therefore lasts days on 5-minute check-ins, and a typical night costs a few percent. Eco mode by day
means most of the panel's output goes into the cell, so the node starts each night full.

## How the server copes with sleeping gateways

A dog that only a sleeping gateway can hear goes quiet between that gateway's check-ins. So when a dog has been
unheard for the alert time, the server holds the "may have left the yard" alert while any sleeping gateway is due
back soon. Each gateway gets exactly one check-in: if it wakes, listens and still doesn't hear the dog, the alert goes
out. As soon as a dog is suspected missing, every sleeping gateway is also asked to stay awake (the request is
delivered when it next wakes), so it listens continuously until the dog is found or the alert is resolved. With
5-minute check-ins, a real alert is at most about one check-in later than it would be with mains-powered gateways.

## Configuration

These keys live under `power` in the node's config (`PUT /api/v1/config` on the node, or the server's gateway page):

```json
{"power": {
  "batt": {"pin": 35, "ratio": 2.0}, "panel": {"pin": 34, "ratio": 5.55},
  "sleep": true, "eco": true,
  "crit_v": 3.90, "low_v": 3.95, "ok_v": 4.00, "light_v": 3.0,
  "eco_wake_min": 5, "night_wake_min": 5, "survival_wake_min": 60, "awake_s": 40,
  "eco_full_v": 4.15, "eco_full_panel_v": 6.0
}}
```

Voltages are as the node reads them, so calibrate the ratios first. See [firmware/blegw/README.md](../firmware/blegw/README.md)
for every key.

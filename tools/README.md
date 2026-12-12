# Tools

Small helpers used while developing. None of them is needed to run the system.

| Tool | What it does |
|---|---|
| `blescan/` | Windows BLE capture tool (.NET, WinRT). `blescan scan <seconds> [active\|passive] [--watch MAC,…]` writes every advert to a CSV in `tools/captures/`; `blescan gatt <MAC>` connects read-only and dumps every service and readable characteristic. Build with `dotnet build -c Release`. |
| `analyse_collar.py` | Summarises one device's adverts from a blescan CSV: intervals, RSSI levels, payload variants and gaps. `python tools/analyse_collar.py tools/captures/<file>.csv <MAC>` |
| `decode_mibeacon.py` | Decodes Xiaomi MiBeacon (FE95) temperature/humidity frames from blescan CSVs (the prototype of the server's sensor profile). |
| `mqtt_watch.py` | A stdlib-only MQTT subscriber that prints a compact line per gateway message: `python -I tools/mqtt_watch.py <broker> "blegw/v1/#" 60`. The broker needs a login: set `MQTT_USER` and `MQTT_PASS` in the environment. |
| `lan_find_esp.py` | Finds ESP32 devices on the LAN (mDNS browse, ping sweep, Espressif MAC prefixes in the ARP table): `python -I tools/lan_find_esp.py 192.168.1.0/24` |

Captures (`tools/captures/`) are ignored by git: they contain the addresses of every Bluetooth device nearby.

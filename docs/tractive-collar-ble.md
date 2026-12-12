# What a Tractive collar advertises over Bluetooth

Observations of a Tractive DOG 6 GPS collar, made with a PC scanner (`tools/blescan`) and the gateways. Nothing
here is official; it's what this project relies on, and the server's `tractive_dog6` profile is built from it.
Other collars or tags can be supported by adding a profile in `server/dogtrack/ble/profiles.py`.

## Adverts

| Field | Value |
|---|---|
| PDU | `ADV_IND` (connectable, undirected), legacy 1M PHY |
| Address | Random static (top bits `11`), fixed per collar, the same as its GATT identity. No rotating private addresses. |
| Flags | `06` |
| 128-bit service UUIDs | `20130001-0719-4b6e-be5d-158ab92fa5a4` (Tractive's own service) |
| Complete local name | 8 characters, the tracker ID shown in the Tractive app |
| Scan response, manufacturer data, TX power | None: the payload is static |
| Interval | ~100 ms for about 10 s after a connection closes, then about **1.65 s** |
| RSSI at a fixed spot | Jumps between two levels ~13 dB apart (probably multipath differing on the three advertising channels), so the server uses medians over a few seconds, not single samples |

So a collar is recognised by the service UUID, and the server can bind each one to a dog by its tracker ID.

## Connections silence it

While any central is connected, the collar **stops advertising completely**, and starts again within seconds of the
connection closing. Two consequences:

- **The Tractive phone app** connects to the collar by itself while it's open, and may hold the connection for a few
  minutes after being closed. Every gateway then loses that collar. Revoking the app's Bluetooth ("Nearby devices")
  permission on the family's phones avoids this; the app keeps working through the cloud (GPS, notifications),
  only its Bluetooth features stop.
- **Gateways must normally only scan.** The server's hourly battery check is the one exception: a GATT session of a
  few seconds, only while the dog is at home and heard by several gateways.

## GATT

| Service | Characteristics | Notes |
|---|---|---|
| `180F` Battery | `2A19` level (read, notify) | What the collar check reads |
| `180A` Device Information | manufacturer, model `TG6C`, hardware, firmware and software revisions (read) | Firmware revision is shown on the page |
| `FE59` Nordic Secure DFU | buttonless DFU | Firmware updates over BLE |
| `20130001-…` and `FD230001-…` | write + notify pairs | Tractive's own protocol, not used here |
| `6E400001-…` Nordic UART | notify only | |

The radio is a Nordic nRF52-series chip. It accepts 2M PHY and negotiates an MTU of 247.

## Notes for receivers

- The classic ESP32 can't receive BLE 5 extended advertising (the ESP32-C3/S3 can). The DOG 6 uses legacy adverts,
  so the classic ESP32 is fine.
- A gateway that scans about 60–90 % of the time catches most of the 1.65 s adverts; batching a couple of seconds of
  them keeps MQTT traffic low.

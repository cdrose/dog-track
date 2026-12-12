"""Decode Xiaomi MiBeacon (service data UUID 0xFE95) adverts from blescan CSV captures.

Prototype of the server-side `xiaomi_mj_ht_v1` device profile. Handles unencrypted MiBeacon v2/v3 frames as sent
by the LYWSDCGQ / MJ_HT_V1 (product id 0x01AA) and similar sensors.

    python -I tools/decode_mibeacon.py tools/captures/*.csv
"""
import csv
import glob
import struct
import sys
from datetime import datetime

PRODUCTS = {0x01AA: "LYWSDCGQ (MJ_HT_V1)", 0x045B: "LYWSD02", 0x055B: "LYWSD03MMC", 0x0347: "CGG1",
            0x0576: "CGG1-ENC", 0x03BC: "MHO-C401"}


def decode(svc: bytes) -> dict | None:
    """Decode the MiBeacon frame that follows the FE95 UUID. Returns None if it isn't a usable frame."""
    if len(svc) < 5:
        return None
    fc, pid, cnt = struct.unpack_from("<HHB", svc, 0)
    out = {"frame_ctl": f"{fc:04x}", "version": fc >> 12, "product_id": pid,
           "product": PRODUCTS.get(pid, f"0x{pid:04x}"), "counter": cnt}
    if fc & 0x0008:
        out["encrypted"] = True        # needs a bind key; not supported here
        return out
    i = 5
    if fc & 0x0010:                    # MAC included (reversed byte order)
        out["mac"] = ":".join(f"{b:02X}" for b in svc[i:i + 6][::-1]); i += 6
    if fc & 0x0020:                    # capability byte
        cap = svc[i]; i += 1
        if cap & 0x20:                 # I/O capability: 2 more bytes
            i += 2
    if fc & 0x0040 and i + 3 <= len(svc):   # object included
        obj, ln = struct.unpack_from("<HB", svc, i); i += 3
        d = svc[i:i + ln]
        out["object"] = f"0x{obj:04x}"
        if obj == 0x1004 and ln == 2:
            out["temp_c"] = struct.unpack("<h", d)[0] / 10
        elif obj == 0x1006 and ln == 2:
            out["humidity_pct"] = struct.unpack("<H", d)[0] / 10
        elif obj == 0x100A and ln >= 1:
            out["battery_pct"] = d[0]
        elif obj == 0x100D and ln == 4:
            t, h = struct.unpack("<hH", d)
            out["temp_c"], out["humidity_pct"] = t / 10, h / 10
        else:
            out["raw"] = d.hex()
    return out


def fe95_from_sections(sections: str) -> bytes | None:
    """blescan 'sections' column: 'TT=HEX TT=HEX'. Service data 16-bit = type 0x16, UUID little-endian first."""
    for part in sections.split():
        typ, _, hexdata = part.partition("=")
        if typ == "16" and hexdata.upper().startswith("95FE"):
            return bytes.fromhex(hexdata[4:])
    return None


def main(paths):
    seen = set()
    rows = []
    for p in paths:
        for r in csv.DictReader(open(p, newline="")):
            svc = fe95_from_sections(r["sections"])
            if not svc:
                continue
            d = decode(svc)
            if not d:
                continue
            key = (r["mac"], d.get("counter"), d.get("object"))
            if key in seen:            # same frame heard twice (adv + rescan) -> keep one
                continue
            seen.add(key)
            rows.append((int(r["t_ms"]), r["mac"], int(r["rssi"]), d))
    rows.sort()
    for t, mac, rssi, d in rows:
        ts = datetime.fromtimestamp(t / 1000).strftime("%H:%M:%S")
        vals = " ".join(f"{k}={d[k]}" for k in ("temp_c", "humidity_pct", "battery_pct", "raw", "encrypted") if k in d)
        mac_ok = "" if d.get("mac") in (None, mac) else f" (frame MAC {d['mac']}!)"
        print(f"{ts} {mac} rssi={rssi:4d} {d['product']} v{d['version']} ctr={d['counter']:3d} obj={d.get('object')} {vals}{mac_ok}")
    print(f"{len(rows)} unique frames from {len({m for _, m, _, _ in rows})} sensors")


if __name__ == "__main__":
    pats = sys.argv[1:] or ["tools/captures/*.csv"]
    main(sorted({p for pat in pats for p in glob.glob(pat)}))

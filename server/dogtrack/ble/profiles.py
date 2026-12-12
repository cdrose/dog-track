"""Device profiles: what a device *is*, how to recognise it, the node track rule it needs, and how to
decode its adverts. Adding a device type = adding a Profile here."""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Callable

from .adparse import AdData

TRACTIVE_UUID = "20130001-0719-4b6e-be5d-158ab92fa5a4"


@dataclass(frozen=True)
class Profile:
    name: str
    track_rule: dict                          # pushed to every node (firmware rule format)
    matches: Callable[[AdData], bool]
    positioning: bool = False                 # keep every sighting (collars)
    sensor: bool = False                      # produces sensor readings
    decode: Callable[[AdData], dict | None] = field(default=lambda ad: None)


# ---- Tractive DOG 6 collar -------------------------------------------------------------

def _tractive_matches(ad: AdData) -> bool:
    return TRACTIVE_UUID in ad.uuids128


def _tractive_decode(ad: AdData) -> dict | None:
    # The advert is static: the name is the tracker ID shown in the Tractive app.
    return {"tracker_id": ad.name} if ad.name else None


TRACTIVE_DOG6 = Profile(
    name="tractive_dog6",
    track_rule={"uuid": TRACTIVE_UUID, "report": "all"},
    matches=_tractive_matches,
    positioning=True,
    decode=_tractive_decode,
)


# ---- Xiaomi MiBeacon (FE95) temperature / humidity sensors -------------------------------

MIBEACON_PRODUCTS = {0x01AA: "LYWSDCGQ", 0x045B: "LYWSD02", 0x055B: "LYWSD03MMC", 0x0347: "CGG1",
                     0x0576: "CGG1-ENC", 0x03BC: "MHO-C401"}


def decode_mibeacon(svc: bytes) -> dict | None:
    """Decode a MiBeacon frame (FE95 service data, after the UUID). Unencrypted v2/v3 objects only."""
    if len(svc) < 5:
        return None
    fc, pid, counter = struct.unpack_from("<HHB", svc, 0)
    out: dict = {"product_id": pid, "model": MIBEACON_PRODUCTS.get(pid, f"0x{pid:04x}"),
                 "version": fc >> 12, "counter": counter}
    if fc & 0x0008:
        out["encrypted"] = True
        return out
    i = 5
    if fc & 0x0010:                                   # MAC included, reversed
        if len(svc) < i + 6:
            return out
        out["mac"] = ":".join(f"{b:02X}" for b in svc[i:i + 6][::-1])
        i += 6
    if fc & 0x0020:                                   # capability
        if len(svc) <= i:
            return out
        cap = svc[i]
        i += 1
        if cap & 0x20:
            i += 2
    if fc & 0x0040 and i + 3 <= len(svc):             # object
        obj, ln = struct.unpack_from("<HB", svc, i)
        i += 3
        d = svc[i:i + ln]
        out["object"] = obj
        if obj == 0x1004 and len(d) == 2:
            out["temp_c"] = struct.unpack("<h", d)[0] / 10
        elif obj == 0x1006 and len(d) == 2:
            out["humidity_pct"] = struct.unpack("<H", d)[0] / 10
        elif obj == 0x100A and len(d) >= 1:
            out["battery_pct"] = d[0]
        elif obj == 0x100D and len(d) == 4:
            t, h = struct.unpack("<hH", d)
            out["temp_c"], out["humidity_pct"] = t / 10, h / 10
        else:
            out["raw"] = d.hex()
    return out


def _mibeacon_matches(ad: AdData) -> bool:
    return "fe95" in ad.service_data16


def _mibeacon_decode(ad: AdData) -> dict | None:
    svc = ad.service_data16.get("fe95")
    return decode_mibeacon(svc) if svc is not None else None


XIAOMI_MIBEACON = Profile(
    name="xiaomi_mibeacon",
    # Product id 0x01AA (LYWSDCGQ) at offset 2 of the service data. Add rules for other models as needed.
    track_rule={"svc_data_uuid": "fe95", "data_match": {"offset": 2, "hex": "aa01"}, "report": "changes"},
    matches=_mibeacon_matches,
    sensor=True,
    decode=_mibeacon_decode,
)

PROFILES: list[Profile] = [TRACTIVE_DOG6, XIAOMI_MIBEACON]
BY_NAME = {p.name: p for p in PROFILES}


def identify(ad: AdData) -> Profile | None:
    for p in PROFILES:
        if p.matches(ad):
            return p
    return None

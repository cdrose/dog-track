"""Parse raw BLE advertising data (AD structures) as forwarded by the gateways (hex)."""
from __future__ import annotations

from dataclasses import dataclass, field


def uuid128_str(le: bytes) -> str:
    """16 little-endian bytes as on air -> canonical lower-case UUID string."""
    h = le[::-1].hex()
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


@dataclass
class AdData:
    flags: int | None = None
    name: str | None = None
    tx_power: int | None = None
    uuids16: list[str] = field(default_factory=list)        # "fe95"
    uuids128: list[str] = field(default_factory=list)       # "20130001-0719-4b6e-be5d-158ab92fa5a4"
    service_data16: dict[str, bytes] = field(default_factory=dict)   # "fe95" -> data after the UUID
    manufacturer: dict[int, bytes] = field(default_factory=dict)     # company id -> data after the id
    malformed: bool = False


def parse(payload: bytes | str) -> AdData:
    data = bytes.fromhex(payload) if isinstance(payload, str) else payload
    ad = AdData()
    i = 0
    while i < len(data):
        ln = data[i]
        if ln == 0:
            break
        if i + 1 + ln > len(data):
            ad.malformed = True
            break
        t, v = data[i + 1], data[i + 2:i + 1 + ln]
        if t == 0x01 and v:
            ad.flags = v[0]
        elif t in (0x08, 0x09):
            ad.name = v.decode("utf-8", "replace")
        elif t == 0x0A and v:
            ad.tx_power = int.from_bytes(v[:1], "little", signed=True)
        elif t in (0x02, 0x03):
            ad.uuids16 += [v[k:k + 2][::-1].hex() for k in range(0, len(v) - 1, 2)]
        elif t in (0x06, 0x07):
            ad.uuids128 += [uuid128_str(v[k:k + 16]) for k in range(0, len(v) - 15, 16)]
        elif t == 0x16 and len(v) >= 2:
            ad.service_data16[v[:2][::-1].hex()] = v[2:]
        elif t == 0xFF and len(v) >= 2:
            ad.manufacturer[int.from_bytes(v[:2], "little")] = v[2:]
        i += 1 + ln
    return ad

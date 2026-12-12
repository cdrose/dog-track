"""Minimal MQTT 3.1.1 subscriber (stdlib only) for watching blegw nodes.

    python -I tools/mqtt_watch.py [host] [topic-filter] [seconds] [--raw]
    python -I tools/mqtt_watch.py 192.168.1.10 "blegw/v1/#" 60

The broker usually needs a login: set MQTT_USER and MQTT_PASS in the environment.

Prints one line per message: time, topic, retained flag and a compact summary of known payloads
(--raw prints the JSON as-is). Also publishes, with --pub TOPIC JSON [--retain].
"""
import json
import os
import socket
import struct
import sys
import time


def enc_str(s: str) -> bytes:
    b = s.encode()
    return struct.pack(">H", len(b)) + b


def enc_len(n: int) -> bytes:
    out = bytearray()
    while True:
        d, n = n % 128, n // 128
        out.append(d | (0x80 if n else 0))
        if not n:
            return bytes(out)


def packet(ptype: int, body: bytes) -> bytes:
    return bytes([ptype]) + enc_len(len(body)) + body


def recv_exact(s, n):
    buf = b""
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("broker closed the connection")
        buf += chunk
    return buf


def recv_packet(s):
    h = recv_exact(s, 1)[0]
    mult, length = 1, 0
    while True:
        d = recv_exact(s, 1)[0]
        length += (d & 0x7F) * mult
        mult *= 128
        if not d & 0x80:
            break
    return h, recv_exact(s, length)


def connect(host, port=1883, client_id="mqtt-watch"):
    """Clean session; logs in with MQTT_USER / MQTT_PASS from the environment when MQTT_USER is set."""
    s = socket.create_connection((host, port), timeout=10)
    user, password = os.environ.get("MQTT_USER", ""), os.environ.get("MQTT_PASS", "")
    flags = 0x02 | (0x80 if user else 0) | (0x40 if user and password else 0)
    body = enc_str("MQTT") + bytes([4, flags]) + struct.pack(">H", 60) + enc_str(f"{client_id}-{int(time.time()) % 10000}")
    if user:
        body += enc_str(user) + (enc_str(password) if password else b"")
    s.sendall(packet(0x10, body))
    h, b = recv_packet(s)
    if h >> 4 != 2 or b[1] != 0:
        raise ConnectionError(f"CONNACK refused: {b!r}")
    return s


def summarise(topic, d):
    kind = topic.rsplit("/", 1)[-1]
    if kind == "adv":
        macs = {}
        for x in d.get("s", []):
            macs.setdefault(x["a"], []).append(x["r"])
        parts = [f"{m} x{len(r)} rssi {min(r)}..{max(r)}" + (" +payload" if any("p" in x and x["a"] == m for x in d["s"]) else "")
                 for m, r in macs.items()]
        return f"seq {d.get('seq')} synced={d.get('synced')} " + "; ".join(parts)
    if kind == "census":
        devs = d.get("d", [])
        trk = [x["a"] for x in devs if x.get("trk")]
        return f"part {d.get('part')}/{d.get('parts')}: {len(devs)} devices" + (f", tracked {trk}" if trk else "")
    if kind == "telemetry":
        return (f"up {d.get('uptime_s')}s heap {d.get('heap')} wifi {d.get('wifi_rssi')} adv/s {d.get('adv_per_s')} "
                f"devices {d.get('devices')} tracked {d.get('track_queued')} dropped {d.get('track_dropped')} pub {d.get('published')}")
    return json.dumps(d)[:300]


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    raw = "--raw" in sys.argv
    host = args[0] if args else "localhost"
    if "--pub" in sys.argv:
        i = sys.argv.index("--pub")
        topic, payload = sys.argv[i + 1], sys.argv[i + 2]
        s = connect(host)
        flags = 0x31 if "--retain" in sys.argv else 0x30
        s.sendall(packet(flags, enc_str(topic) + payload.encode()))
        s.sendall(packet(0xE0, b""))
        s.close()
        print(f"published to {topic}")
        return
    filt = args[1] if len(args) > 1 else "blegw/v1/#"
    secs = float(args[2]) if len(args) > 2 else 60
    s = connect(host)
    s.sendall(packet(0x82, struct.pack(">H", 1) + enc_str(filt) + b"\x00"))
    s.settimeout(1)
    end, last_ping = time.time() + secs, time.time()
    print(f"subscribed to {filt} on {host} for {secs:.0f} s", flush=True)
    while time.time() < end:
        if time.time() - last_ping > 30:
            s.sendall(packet(0xC0, b""))
            last_ping = time.time()
        try:
            h, b = recv_packet(s)
        except socket.timeout:
            continue
        if h >> 4 != 3:
            continue
        tl = struct.unpack(">H", b[:2])[0]
        topic = b[2:2 + tl].decode()
        off = 2 + tl + (2 if (h >> 1) & 3 else 0)
        payload = b[off:]
        ret = " [retained]" if h & 1 else ""
        ts = time.strftime("%H:%M:%S")
        try:
            d = json.loads(payload)
            text = json.dumps(d) if raw else summarise(topic, d)
        except ValueError:
            text = payload[:200].decode(errors="replace")
        print(f"{ts} {topic}{ret} ({len(payload)} B): {text}", flush=True)


if __name__ == "__main__":
    main()

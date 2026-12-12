"""Find ESP devices on the local network (stdlib only, Windows-friendly).

    python -I tools/lan_find_esp.py 192.168.1.0/24

1. mDNS browse for Arduino OTA (_arduino._tcp), ESPHome, HTTP and a few other services.
2. Ping-sweep the subnet so the OS ARP table is populated.
3. List ARP entries whose MAC prefix is an Espressif OUI (plus any mDNS responders).
"""
import ipaddress
import re
import socket
import struct
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

SERVICES = ["_arduino._tcp.local", "_esphomelib._tcp.local", "_http._tcp.local", "_mqtt._tcp.local",
            "_dogtrack._tcp.local"]

# Espressif Systems OUIs (IEEE registry; not exhaustive but covers ESP8266/ESP32/S2/S3/C3/C6 parts seen in the wild).
ESPRESSIF_OUI = {
    "18FE34", "240AC4", "246F28", "24A160", "24B2DE", "24D7EB", "24DCC3", "2C3AE8", "2CF432", "30AEA4", "3083 98".replace(" ", ""),
    "34865D", "348518", "349454", "34AB95", "34B472", "3C6105", "3C71BF", "3CE90E", "4022D8", "404CCA", "409151",
    "40F520", "441793", "483FDA", "4827E2", "4C11AE", "4C7525", "4CEBD6", "500291", "543204", "5443B2", "58BF25",
    "58CF79", "5CCF7F", "600194", "6055F9", "64B708", "64E833", "686725", "68B6B3", "68C63A", "7097 41".replace(" ", ""),
    "70039F", "7004 1D".replace(" ", ""), "7821 84".replace(" ", ""), "78E36D", "7C2C67", "7C7398", "7C87CE", "7C9EBD",
    "7CDFA1", "80646F", "807D3A", "840D8E", "84CCA8", "84F3EB", "84F703", "8CAAB5", "8CCE4E", "90380C", "94 3C C6".replace(" ", ""),
    "94B555", "94B97E", "94E686", "98CDAC", "98F4AB", "9C9C1F", "A020A6", "A0764E", "A0B765", "A47B9D", "A4CF12",
    "A4E57C", "A842E3", "AC0BFB", "AC67B2", "B0A732", "B0B21C", "B48A0A", "B4E62D", "B8D61A", "BCDDC2", "BCFF4D",
    "C044 60".replace(" ", ""), "C45BBE", "C4 4F 33".replace(" ", ""), "C4DD57", "C4DEE2", "C82B96", "C8C9A3", "C8F09E",
    "CC50E3", "CC7B5C", "CC8DA2", "D48AFC", "D4D4DA", "D4F98D", "D8A01D", "D8BC38", "D8BFC0", "D8F15B", "DC4F22",
    "DC5475", "DCDA0C", "E05A1B", "E09806", "E0E2E6", "E465B8", "E831CD", "E868E7", "E89F6D", "E8DB84", "EC6260",
    "ECDA3B", "ECFABC", "F008D1", "F09E9E", "F412FA", "F4CFA2", "FCB467", "FCF5C4", "083AF2", "083A8D", "08B61F",
    "08D1F9", "0CB815", "0CDC7E", "100521".replace(" ", ""), "10521C", "10913D", "1097BD", "142B2F", "18 8B 0E".replace(" ", ""),
    "1C9DC2", "2462AB", "246F28", "2C BC BB".replace(" ", ""), "30C6F7", "30C922", "3485 18".replace(" ", ""),
}


def mdns_browse(timeout=3.0):
    """Send PTR queries for SERVICES to 224.0.0.251:5353 and collect responders (name -> ip, plus raw names)."""
    def qname(n):
        return b"".join(bytes([len(p)]) + p.encode() for p in n.split(".")) + b"\x00"

    msg = struct.pack(">HHHHHH", 0, 0, len(SERVICES), 0, 0, 0)
    for s in SERVICES:
        msg += qname(s) + struct.pack(">HH", 12, 0x8001)  # PTR, QU bit set -> unicast reply welcome
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
    sock.bind(("", 0))
    sock.settimeout(0.3)
    found = {}
    end = time.time() + timeout
    sent = 0
    while time.time() < end:
        if sent < 3:
            sock.sendto(msg, ("224.0.0.251", 5353)); sent += 1
        try:
            data, (ip, _) = sock.recvfrom(9000)
        except socket.timeout:
            continue
        names = set(m.decode("latin-1") for m in re.findall(rb"[\x20-\x7e]{3,}", data))
        found.setdefault(ip, set()).update(names)
    sock.close()
    return found


def ping(ip):
    subprocess.run(["ping", "-n", "1", "-w", "400", str(ip)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def arp_table():
    out = subprocess.run(["arp", "-a"], capture_output=True, text=True).stdout
    return {m.group(1): m.group(2).upper().replace("-", ":")
            for m in re.finditer(r"(\d+\.\d+\.\d+\.\d+)\s+([0-9a-fA-F]{2}(?:-[0-9a-fA-F]{2}){5})\s+dynamic", out)}


def hostname(ip):
    try:
        return socket.gethostbyaddr(ip)[0]
    except OSError:
        return ""


def main():
    net = ipaddress.ip_network(sys.argv[1] if len(sys.argv) > 1 else "192.168.1.0/24", strict=False)
    print(f"mDNS browse for {', '.join(SERVICES)} ...")
    md = mdns_browse()
    for ip, names in sorted(md.items(), key=lambda kv: tuple(map(int, kv[0].split(".")))):
        interesting = sorted(n for n in names if any(k in n.lower() for k in ("arduino", "esp", "_tcp", ".local", "board=", "auth")))
        print(f"  {ip:15s} {' | '.join(interesting)[:300]}")
    if not md:
        print("  (no mDNS responses)")

    print(f"\nPing sweep {net} ...")
    with ThreadPoolExecutor(64) as ex:
        list(ex.map(ping, net.hosts()))
    arp = {ip: mac for ip, mac in arp_table().items() if ipaddress.ip_address(ip) in net}
    print(f"{len(arp)} hosts in ARP table\n")
    print("Espressif devices (by MAC OUI):")
    esp = [(ip, mac) for ip, mac in arp.items() if mac.replace(":", "")[:6] in ESPRESSIF_OUI]
    for ip, mac in sorted(esp, key=lambda x: tuple(map(int, x[0].split(".")))):
        tag = " [mDNS: " + ", ".join(sorted(n for n in md.get(ip, []) if "_tcp" in n or "arduino" in n.lower()))[:120] + "]" if ip in md else ""
        print(f"  {ip:15s} {mac}  {hostname(ip)}{tag}")
    if not esp:
        print("  (none)")
    others = [ip for ip in md if ip not in dict(esp)]
    if others:
        print("\nOther mDNS responders:", ", ".join(sorted(others)))


if __name__ == "__main__":
    main()

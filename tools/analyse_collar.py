"""Summarise one device's adverts from a blescan CSV capture: intervals, RSSI, payload variants, gaps.

    python tools/analyse_collar.py tools/captures/<file>.csv <MAC>
"""
import csv, sys, statistics as st
from collections import Counter
from datetime import datetime

if len(sys.argv) != 3:
    sys.exit(__doc__)
path, mac = sys.argv[1], sys.argv[2].upper()
rows = [r for r in csv.DictReader(open(path, newline="")) if r["mac"] == mac]
allrows = sum(1 for _ in open(path)) - 1
if not rows:
    sys.exit(f"no adverts from {mac} in {allrows} rows")

def ts(ms): return datetime.fromtimestamp(int(ms) / 1000).strftime("%H:%M:%S.%f")[:-3]

adv = [r for r in rows if r["scan_resp"] != "True"]
sr = [r for r in rows if r["scan_resp"] == "True"]
t = [int(r["t_ms"]) for r in adv]
gaps = [b - a for a, b in zip(t, t[1:])]
span = (t[-1] - t[0]) / 1000 if len(t) > 1 else 0
print(f"{mac}: {len(rows)} rows ({len(adv)} adverts, {len(sr)} scan responses) of {allrows} in file")
print(f"first {ts(t[0])}  last {ts(t[-1])}  span {span:.1f}s  rate {len(adv)/span if span else 0:.2f}/s")
if gaps:
    q = st.quantiles(gaps, n=20) if len(gaps) >= 20 else None
    print(f"gap ms: min {min(gaps)} median {st.median(gaps):.0f} mean {st.mean(gaps):.0f} max {max(gaps)}"
          + (f"  p5 {q[0]:.0f} p95 {q[-1]:.0f}" if q else ""))
    hist = Counter(min(g // 100 * 100, 3000) for g in gaps)
    print("gap histogram (100 ms bins, 3000 = >=3s):", " ".join(f"{k}:{v}" for k, v in sorted(hist.items())))
    big = [(ts(t[i]), g) for i, g in enumerate(gaps) if g > 5000]
    print(f"gaps > 5 s: {len(big)}", big[:15])
rs = [int(r["rssi"]) for r in rows]
print(f"rssi min {min(rs)} median {st.median(rs)} max {max(rs)} stdev {st.pstdev(rs):.1f}")
for label, key in [("adv types", "adv_type"), ("addr types", "addr_type"), ("names", "name"), ("uuids", "uuids"),
                   ("tx_power", "tx_power"), ("mfg", "mfg")]:
    print(f"{label}: {dict(Counter(r[key] for r in rows))}")
print("payload variants (adverts):")
for s, n in Counter(r["sections"] for r in adv).most_common(20):
    print(f"  {n:5d}  {s}")
print("payload variants (scan responses):")
for s, n in Counter(r["sections"] for r in sr).most_common(10):
    print(f"  {n:5d}  {s}")
# how the 0x06 (128-bit UUID) and other sections change over time
print("payload changes over time:")
prev = None
for r in adv:
    if r["sections"] != prev:
        print(f"  {ts(r['t_ms'])} rssi={r['rssi']} {r['sections']}")
        prev = r["sections"]

"""Push a firmware image to a blegw node over Wi-Fi and wait for it to come back.

    python scripts/ota_push.py <host-or-ip> <firmware.bin>

Used by `pio run -e esp32dev-ota -t upload --upload-port <host>`; also handy on its own.
An adopted node needs its access token: set BLEGW_TOKEN (the server's gateway page shows it).
The image's SHA-256 goes along in an X-SHA256 header; the node installs the image only if it matches
what it wrote to flash.
"""
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request


TOKEN = os.environ.get("BLEGW_TOKEN", "").strip()
AUTH = {"Authorization": f"Bearer {TOKEN}"} if TOKEN else {}


def get_status(base, timeout=3):
    req = urllib.request.Request(base + "/api/v1/status", headers=AUTH)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            sys.exit("the node is adopted: set BLEGW_TOKEN to its access token" if not TOKEN
                     else "the node did not accept BLEGW_TOKEN")
        raise


def main():
    if len(sys.argv) != 3 or not sys.argv[1]:
        sys.exit("usage: ota_push.py <host-or-ip> <firmware.bin>   (with pio: --upload-port <host>)")
    host, path = sys.argv[1], sys.argv[2]
    base = host.rstrip("/") if host.startswith("http") else f"http://{host}"

    before = get_status(base, timeout=10)
    print(f"{before['node_id']} at {base}: running {before['firmware']['version']} on {before['firmware']['partition']}")

    with open(path, "rb") as f:
        data = f.read()
    digest = hashlib.sha256(data).hexdigest()
    print(f"uploading {os.path.basename(path)} ({len(data) / 1024:.0f} KB, sha256 {digest[:16]}...) ...", flush=True)
    req = urllib.request.Request(base + "/api/v1/ota", data=data, method="POST",
                                 headers={"Content-Type": "application/octet-stream", "X-SHA256": digest, **AUTH})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            res = json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"node rejected the image: {e.code} {e.read().decode(errors='replace')}")
    verified = " (sha256 verified)" if res.get("sha256_verified") else " (node did not check sha256: firmware < 0.7.0)"
    print(f"installed {res['version']} into {res['partition']} in {time.time() - t0:.1f} s{verified}; node rebooting")

    time.sleep(4)
    deadline = time.time() + 90
    while time.time() < deadline:
        try:
            s = get_status(base)
        except OSError:
            time.sleep(2)
            continue
        fw = s["firmware"]
        state = "pending verify" if fw["pending_verify"] else "confirmed"
        print(f"back online after {time.time() - t0:.0f} s: {fw['version']} on {fw['partition']} ({state})")
        if fw["partition"] == before["firmware"]["partition"]:
            sys.exit("WARNING: still on the old partition - the new image was rolled back")
        return
    sys.exit("node did not come back within 90 s")


if __name__ == "__main__":
    main()

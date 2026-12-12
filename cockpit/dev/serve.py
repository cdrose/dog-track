"""Preview the Cockpit page without Cockpit.

    python cockpit/dev/serve.py [--port 9091] [--api http://127.0.0.1:8081] [--readonly]

Serves cockpit/dogtrack at /dogtrack/, a stand-in cockpit.js at /base1/cockpit.js (public/cockpit.js,
with read-only mode turned off), and forwards /api/* to a dogtrack server: a local one (for instance
`python -m dogtrack --demo` in server/, which simulates gateways and dogs), or the real one through an
SSH tunnel (ssh -L 8081:127.0.0.1:8080 $USER@192.168.1.10).
Open http://127.0.0.1:9091/dogtrack/index.html

--readonly previews the read-only LAN view: the stand-in stays read-only, and like the server's public
port (server/dogtrack/public.py) only the GET endpoints that view reads are passed on; anything else
under /api/ gets 404, and any other method 405.
"""
from __future__ import annotations

import argparse
import http.server
import importlib.util
import mimetypes
import re
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLUGIN = HERE.parent / "dogtrack"
PUBLIC_PY = HERE.parent.parent / "server" / "dogtrack" / "public.py"

# Copy of READ_ONLY_API in server/dogtrack/public.py, used when that file can't be loaded (e.g. the
# cockpit/ folder on its own). Keep the two in step.
_READ_ONLY_API_FALLBACK = re.compile(r"/api/v1/(?:health|nodes|site|site/image|dogs|positions|events)")


def read_only_api() -> re.Pattern:
    """The server's own allowlist (loaded from public.py by path), or the copy above."""
    try:
        spec = importlib.util.spec_from_file_location("_dogtrack_public", PUBLIC_PY)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.READ_ONLY_API
    except Exception:                                    # noqa: BLE001 - any failure: use the copy
        return _READ_ONLY_API_FALLBACK


class Handler(http.server.BaseHTTPRequestHandler):
    api = "http://127.0.0.1:8081"
    readonly = False
    allowed = _READ_ONLY_API_FALLBACK

    def _send(self, code: int, body: bytes, ctype: str, headers: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # same policy shape as Cockpit's (default-src 'self' + the manifest's img-src)
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; object-src 'none'")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _proxy(self) -> None:
        if self.readonly:
            if self.command != "GET":
                return self._send(405, b"This is the read-only view. Make changes in Cockpit.", "text/plain",
                                  {"Allow": "GET"})
            if not self.allowed.fullmatch(self.path.split("?")[0]):
                return self._send(404, b"Not found", "text/plain")
        n = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(n) if n else None
        headers = {"Content-Type": self.headers.get("Content-Type", "application/json")}
        if self.headers.get("X-Requested-With"):
            headers["X-Requested-With"] = self.headers["X-Requested-With"]
        req = urllib.request.Request(self.api + self.path, data=data, method=self.command, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                self._send(r.status, r.read(), r.headers.get("Content-Type", "application/json"))
        except urllib.error.HTTPError as e:
            self._send(e.code, e.read(), "application/json")
        except OSError as e:
            self._send(502, str(e).encode(), "text/plain")

    def do_GET(self) -> None:
        if self.path.startswith("/api/"):
            return self._proxy()
        path = self.path.split("?")[0]
        if path == "/base1/cockpit.js":
            js = (HERE.parent / "public" / "cockpit.js").read_bytes()
            if not self.readonly:
                js += b"\nwindow.cockpit.dogtrackReadOnly = false;\n"
            return self._send(200, js, "text/javascript")
        elif path.startswith("/dogtrack/"):
            f = (PLUGIN / path[len("/dogtrack/"):]).resolve()
            if PLUGIN not in f.parents and f != PLUGIN:
                return self._send(403, b"no", "text/plain")
        else:
            return self._send(404, b"not found", "text/plain")
        if not f.is_file():
            return self._send(404, b"not found", "text/plain")
        self._send(200, f.read_bytes(), mimetypes.guess_type(f.name)[0] or "application/octet-stream")

    def _other(self) -> None:
        if self.path.startswith("/api/"):
            return self._proxy()
        self._send(405, b"Method not allowed", "text/plain", {"Allow": "GET"})

    do_PUT = do_PATCH = do_POST = do_DELETE = _other

    def log_message(self, fmt, *args):
        pass


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=9091)
    ap.add_argument("--api", default="http://127.0.0.1:8081")
    ap.add_argument("--readonly", action="store_true", help="preview the read-only LAN view")
    a = ap.parse_args()
    Handler.api = a.api.rstrip("/")
    Handler.readonly = a.readonly
    if a.readonly:
        Handler.allowed = read_only_api()
    print(f"http://127.0.0.1:{a.port}/dogtrack/index.html  (API: {Handler.api}"
          f"{', read-only' if a.readonly else ''})", flush=True)
    http.server.ThreadingHTTPServer(("127.0.0.1", a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()

"""Read-only view for anyone on the LAN, on its own port (DOGTRACK_PUBLIC_PORT, default 8090).

It serves the Dog Tracking page (the same files as the Cockpit page, with a stand-in cockpit.js that
switches the page to read-only) and passes through only the GET endpoints that page reads. Every write
(yard picture, gateway placement, dog names) and everything else on the API stays on the main port,
which is published on 127.0.0.1 only and reached through Cockpit, behind its login.

Layout of the web directory (DOGTRACK_WEB_DIR; in the repo this is cockpit/):
    dogtrack/index.html, dogtrack/dogtrack.js, dogtrack/dogtrack.css   the page
    public/cockpit.js                                                    the read-only stand-in
Without it (e.g. an installed package and no DOGTRACK_WEB_DIR) only the read-only API is served.

Requests passed through are marked with guard.PUBLIC_SCOPE_KEY: the main app's Host check is for its own
port (LAN clients reach this one under the server's LAN name or address).
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

from .guard import PUBLIC_SCOPE_KEY

log = logging.getLogger("dogtrack.public")

# GET endpoints the page reads. Anything else under /api/ is not reachable on this port.
READ_ONLY_API = re.compile(
    r"/api/v1/(?:health|nodes|site|site/image|dogs|positions|events)"
)

PAGE_FILES = {"index.html": "text/html; charset=utf-8",
              "dogtrack.js": "text/javascript; charset=utf-8",
              "dogtrack.css": "text/css; charset=utf-8"}

SECURITY_HEADERS = [
    (b"content-security-policy",
     b"default-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"cache-control", b"no-cache"),
]


class PublicApp:
    """Plain ASGI app, run with lifespan="off" (the main server runs the app's lifespan). API requests that
    pass the checks are handed to the main app, so they share its database connection and state."""

    def __init__(self, main_app, web_dir: str | Path | None):
        self.main = main_app
        self.files: dict[str, tuple[Path, str]] = {}
        root = Path(web_dir) if web_dir else None
        if root and root.is_dir():
            for name, ctype in PAGE_FILES.items():
                self.files[f"/dogtrack/{name}"] = (root / "dogtrack" / name, ctype)
            self.files["/base1/cockpit.js"] = (root / "public" / "cockpit.js", "text/javascript; charset=utf-8")
        missing = [str(p) for p, _ in self.files.values() if not p.is_file()]
        if not self.files or missing:
            log.warning("read-only page files missing (%s); serving the read-only API only. Set DOGTRACK_WEB_DIR "
                        "to the directory with dogtrack/ and public/ in it.",
                        ", ".join(missing) or (f"no directory {str(web_dir)!r}" if web_dir else "no web dir set"))
            self.files = {}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return
        path, method = scope["path"], scope["method"]

        if path.startswith("/api/"):
            if method != "GET":
                return await _text(send, 405, "This is the read-only view. Make changes in Cockpit.",
                                   [(b"allow", b"GET")])
            if not READ_ONLY_API.fullmatch(path):
                return await _text(send, 404, "Not found")
            return await self.main({**scope, PUBLIC_SCOPE_KEY: True}, receive, send)

        if method not in ("GET", "HEAD"):
            return await _text(send, 405, "Method not allowed", [(b"allow", b"GET, HEAD")])
        if path in ("/", "/dogtrack", "/dogtrack/"):
            if not self.files:
                return await _text(send, 503, "The page files are not installed on this server (DOGTRACK_WEB_DIR).")
            return await _respond(send, 302, b"", [(b"location", b"/dogtrack/index.html")])
        f = self.files.get(path)
        if not f:
            return await _text(send, 404, "Not found")
        body = f[0].read_bytes()
        return await _respond(send, 200, b"" if method == "HEAD" else body,
                              [(b"content-type", f[1].encode())], length=len(body))


async def _respond(send, code: int, body: bytes, headers=(), length: int | None = None):
    hdrs = [*headers, *SECURITY_HEADERS, (b"content-length", str(len(body) if length is None else length).encode())]
    await send({"type": "http.response.start", "status": code, "headers": hdrs})
    await send({"type": "http.response.body", "body": body})


async def _text(send, code: int, text: str, headers=()):
    await _respond(send, code, text.encode(), [(b"content-type", b"text/plain; charset=utf-8"), *headers])

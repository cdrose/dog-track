"""Request checks for the full API, which has no login of its own (it relies on being reachable only from
the server itself, through Cockpit's bridge or an SSH tunnel).

Two cheap defences against a web page in someone's browser talking to it anyway:

- Host header. A DNS-rebinding page reaches 127.0.0.1 under its own host name, so any request whose Host
  isn't in DOGTRACK_ALLOWED_HOSTS gets 400. ("*" turns the check off; a request without a Host header can't
  come from a browser and is let through.)
- Changes need a non-simple request. A cross-site page can send a "simple" POST/PUT/PATCH/DELETE without a
  CORS preflight, but only without custom headers and only with a form or text/plain content type (or none).
  So every request that changes something must carry either `Content-Type: application/json` or an
  `X-Requested-With` header (any value), otherwise it gets 403. The API answers no CORS preflight, so a
  browser never sends such a request cross-site.

The read-only LAN view (public.py) hands its GET requests to the same app; it marks them with
PUBLIC_SCOPE_KEY so they skip the host check (LAN clients use the server's own name or address)."""
from __future__ import annotations

import json

PUBLIC_SCOPE_KEY = "dogtrack.public"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
DEFAULT_ALLOWED_HOSTS = ("127.0.0.1", "localhost", "[::1]")


def host_name(host: str) -> str:
    """'127.0.0.1:8080' -> '127.0.0.1', '[::1]:8080' -> '[::1]', 'Example.org' -> 'example.org'."""
    host = host.strip().lower()
    if host.startswith("["):
        end = host.find("]")
        return host[:end + 1] if end > 0 else host
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def _is_json(content_type: str) -> bool:
    mime = content_type.split(";", 1)[0].strip().lower()
    return mime == "application/json" or (mime.startswith("application/") and mime.endswith("+json"))


class ApiGuard:
    """ASGI middleware: the host and request-header checks above."""

    def __init__(self, app, allowed_hosts=DEFAULT_ALLOWED_HOSTS):
        self.app = app
        hosts = {host_name(h) for h in allowed_hosts if h.strip()}
        self.any_host = "*" in hosts
        self.allowed = frozenset(hosts - {"*"})

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get(PUBLIC_SCOPE_KEY):
            return await self.app(scope, receive, send)
        headers = {}
        for k, v in scope.get("headers") or ():
            headers.setdefault(k.decode("latin-1").lower(), v.decode("latin-1"))
        host = headers.get("host")
        if host is not None and not self.any_host and host_name(host) not in self.allowed:
            return await _reject(send, 400, "Invalid host header (see DOGTRACK_ALLOWED_HOSTS).")
        if (scope["method"] not in SAFE_METHODS and "x-requested-with" not in headers
                and not _is_json(headers.get("content-type", ""))):
            return await _reject(send, 403, "Requests that change something need Content-Type: application/json "
                                            "or an X-Requested-With header.")
        return await self.app(scope, receive, send)


async def _reject(send, status: int, detail: str) -> None:
    body = json.dumps({"detail": detail}).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})

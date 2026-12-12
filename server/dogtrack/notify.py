"""Push notifications through ntfy (https://ntfy.sh, or a self-hosted ntfy server).

The phones run the ntfy Android app subscribed to one topic. Anyone who knows a topic on a public server
can read it, so the topic is a long random name (the page makes one), and an access token can be added
for a reserved topic or a self-hosted server with access control. Priority 5 ("max") notifications can be
set on the phone to break through Do Not Disturb.

Uses only the standard library (urllib in a worker thread), so there is no extra dependency."""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import urllib.error
import urllib.request

from . import presence
from .alerts import Alert
from .util import now_ms

log = logging.getLogger("dogtrack.notify")

TIMEOUT_S = 10
RETRY_DELAYS_S = (10, 60, 300)


def _post(url: str, token: str, body: dict) -> None:
    req = urllib.request.Request(url.rstrip("/") + "/", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "dogtrack"})
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
            r.read()
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = json.loads(e.read().decode() or "{}").get("error", "")
        except ValueError:
            pass
        raise RuntimeError(f"ntfy said {e.code}{': ' + detail if detail else ''}") from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"can't reach {url}: {e.reason}") from None


class Notifier:
    def __init__(self, conn: sqlite3.Connection, dry_run: bool = False):
        self.conn = conn
        self.dry_run = dry_run                  # demo mode: count alerts as sent, never touch the network
        self.last_ok: int | None = None
        self.last_error: str | None = None
        self.last_error_at: int | None = None
        self.sent = 0
        self.failed = 0
        self._tasks: set[asyncio.Task] = set()

    def body(self, a: Alert, cfg: dict) -> dict:
        b = {"topic": cfg["topic"], "title": a.title, "message": a.message, "priority": a.priority, "tags": a.tags}
        if cfg.get("click_url"):
            b["click"] = cfg["click_url"]
        return b

    async def send_now(self, a: Alert) -> None:
        """One attempt, errors raised (the page's "Send a test" button)."""
        cfg = presence.get_config(self.conn)
        if not cfg["topic"]:
            raise RuntimeError("no topic set")
        if self.dry_run:
            self._ok()
            return
        await asyncio.to_thread(_post, cfg["ntfy_url"], presence.get_token(self.conn), self.body(a, cfg))
        self._ok()

    def dispatch(self, alerts: list[Alert]) -> None:
        """Send in the background with retries; does nothing while pushing is off or not set up."""
        cfg = presence.get_config(self.conn)
        if not (cfg["enabled"] and cfg["topic"]):
            return
        for a in alerts:
            if self.dry_run:
                self._ok()
                continue
            t = asyncio.create_task(self._deliver(a, cfg, presence.get_token(self.conn)))
            self._tasks.add(t)
            t.add_done_callback(self._tasks.discard)

    async def _deliver(self, a: Alert, cfg: dict, token: str) -> None:
        body = self.body(a, cfg)
        for attempt, delay in enumerate((0, *RETRY_DELAYS_S)):
            if delay:
                await asyncio.sleep(delay)
            try:
                await asyncio.to_thread(_post, cfg["ntfy_url"], token, body)
                self._ok()
                return
            except Exception as e:                      # network trouble: try again later
                self.last_error, self.last_error_at = str(e), now_ms()
                log.warning("push %r failed (attempt %d): %s", a.title, attempt + 1, e)
        self.failed += 1
        self.conn.execute("INSERT INTO events(ts, kind, severity, addr, node_id, payload) VALUES (?,?,?,?,?,?)",
                          (now_ms(), "alert_failed", "warning", a.addr, a.node_id,
                           json.dumps({"title": a.title, "error": self.last_error})))

    async def close(self) -> None:
        """Stop deliveries still waiting for a retry (at shutdown, before the database closes)."""
        tasks = list(self._tasks)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _ok(self) -> None:
        self.sent += 1
        self.last_ok = now_ms()

    def status(self) -> dict:
        return {"sent": self.sent, "failed": self.failed, "last_ok": self.last_ok,
                "last_error": self.last_error, "last_error_at": self.last_error_at}

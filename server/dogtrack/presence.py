"""Dog presence watch and alerts (silence only: there are no zones yet).

Only named collars (the `dogs` table) are watched. Per dog:

  home     some gateway hears it.
  missing  no gateway has heard it for `absent_after_s` (default 5 min): an urgent push, then reminders
           every `remind_every_s` (at most `max_reminders`). Heard again (3+ adverts within 30 s) -> home,
           with a "back" notice.
  walk     set from the page ("on a walk"): alerts are muted. It ends by itself once the dog has been
           away and is heard again, or when the walk time runs out (still away then -> missing + alert).
           Without an end time (walk_until NULL) the dog is "away", e.g. for days: muted until it is heard
           back home. If it hasn't left after AWAY_LEAVE_MS, watching starts again.

Solar/battery gateways (fw 0.5) may sleep: a node whose status is "sleeping" said when it will be back, so
it isn't offline; it gets an alert only if it misses that time ("didn't wake"), and one when it drops into
low-battery (survival) mode and when it recovers. In eco mode (fw 0.6) such a node sleeps by day too and
checks in every few minutes, so a dog only it can hear goes quiet between check-ins. A dog's "may have left"
alert therefore waits (at most HOLD_MAX_MS longer) while any eco/night gateway is asleep and due back
within that time, or has only just woken and is still listening. That includes gateways that haven't heard
the dog lately: it may have wandered over to one while it slept. Each gateway gets one check-in: once it
has listened LISTEN_AFTER_WAKE_MS since the dog was last heard without hearing it, it no longer holds the
alert, so a gateway that keeps waking without hearing the dog can't keep renewing the hold. As soon as a
dog is suspected missing (its alert held), every eco/night gateway is asked to stay awake (queued until it
next wakes) so it listens continuously; that is cancelled once no dog is missing or suspected.

Blind time doesn't count. While no gateway is reporting (all offline, broker down, server just started)
the system can't tell where the dogs are, so each dog's silence is measured from when it could see again,
and one system alert goes out instead. A single gateway offline for `gateway_after_s` gets its own alert.

`Watch.tick()` only decides; it returns the alerts, and the caller sends them (notify.py). Every alert
is also logged as an event (alerts.log_alert).
"""
from __future__ import annotations

import logging
import sqlite3
import time
from typing import Callable, NamedTuple

from .alerts import DEFAULT, HIGH, LOW, URGENT, Alert, fmt_dur, log_alert
from .db import get_json_config, get_setting, set_setting, update_json_config
from .ingest import parse_power, wake_deadline

log = logging.getLogger("dogtrack.presence")

TICK_S = 5
HOLD_MAX_MS = 15 * 60_000        # longest a "may have left" alert waits for a sleeping gateway's check-in
LISTEN_AFTER_WAKE_MS = 45_000    # a gateway that just woke gets this long to hear the dog
AWAY_LEAVE_MS = 24 * 3600_000    # a dog set to "away" that is still home after this is watched again
MISSING_WAKE_MIN = 30            # a dog went missing: keep eco/night gateways awake this long
SLEEP_MODES = ("eco", "night")   # not survival: a low battery shouldn't be run down further
BACK_WINDOW_MS = 30_000          # "heard again" = at least BACK_MIN_ADVERTS adverts in this window
BACK_MIN_ADVERTS = 3
REPORTING_MS = 60_000            # a gateway counts as reporting if its last message is this recent

DEFAULTS = {
    "enabled": False,            # push notifications on/off (alerts are logged as events either way)
    "ntfy_url": "https://ntfy.sh",
    "topic": "",
    "click_url": "",             # opened when the notification is tapped (e.g. the read-only map)
    "absent_after_s": 300,
    "remind_every_s": 900,
    "max_reminders": 2,
    "gateway_after_s": 120,
}
CONFIG_KEY = "alerts"
TOKEN_KEY = "alerts_ntfy_token"


def get_config(conn: sqlite3.Connection) -> dict:
    return get_json_config(conn, CONFIG_KEY, DEFAULTS)


def set_config(conn: sqlite3.Connection, changes: dict) -> dict:
    return update_json_config(conn, CONFIG_KEY, DEFAULTS, changes)


def get_token(conn: sqlite3.Connection) -> str:
    return get_setting(conn, TOKEN_KEY) or ""


def set_token(conn: sqlite3.Connection, token: str) -> None:
    set_setting(conn, TOKEN_KEY, token)


def _hm(ms: int) -> str:
    return time.strftime("%H:%M", time.localtime(ms / 1000))


def _sleep_window_ms(power: dict) -> int:
    """How long a node that just fell asleep may be quiet before it's overdue: its sleep plus the wake grace."""
    return wake_deadline(int(power.get("sleep_s") or 0) * 1000, power)


class _Heard(NamedTuple):
    silent: int                  # ms since the dog was last heard (or since the watch could see)
    node: str | None             # the gateway that heard it last
    where: str                   # "Last heard 12:03 by Kitchen (-71 dBm)." for the messages


class Watch:
    def __init__(self, conn: sqlite3.Connection, now: int):
        self.conn = conn
        self.watch_from = now            # silence before this doesn't count (server start, blind spells)
        self.blind_since: int | None = None
        self.blind_alerted = False
        self.gw_alerted: set[str] = set()
        self.low_alerted: set[str] = set()
        self.wake: Callable[[str, int], object] | None = None   # wake(node_id, minutes): stay awake (0 cancels)
        self.suspect: set[str] = set()   # dogs unheard past absent_after_s whose alert is held

    # ---- helpers -----------------------------------------------------------------------

    def _node_label(self, node_id: str | None) -> str:
        if not node_id:
            return "no gateway"
        r = self.conn.execute("SELECT name FROM nodes WHERE id=?", (node_id,)).fetchone()
        return (r["name"] if r and r["name"] else node_id)

    def _last_heard(self, addr: str) -> tuple[int | None, str | None, int | None]:
        r = self.conn.execute("SELECT node_id, last_rssi, last_seen FROM ble_device_nodes WHERE addr=? "
                              "ORDER BY last_seen DESC LIMIT 1", (addr,)).fetchone()
        d = self.conn.execute("SELECT last_seen FROM ble_devices WHERE addr=?", (addr,)).fetchone()
        return (d["last_seen"] if d else None, r["node_id"] if r else None, r["last_rssi"] if r else None)

    def _heard_again(self, addr: str, now: int, after: int) -> bool:
        n = self.conn.execute("SELECT count(*) FROM sightings_raw WHERE addr=? AND ts > ?",
                              (addr, max(now - BACK_WINDOW_MS, after))).fetchone()[0]
        return n >= BACK_MIN_ADVERTS

    def _waiting_gateway(self, heard_at: int, deadline: int, now: int) -> str | None:
        """A sleeping gateway that hasn't had its say since the dog was last heard (at `heard_at`): asleep and
        due back by `deadline`, or just woken and still listening. Any eco/night gateway counts, not only one
        that heard the dog before: the dog may have wandered over to it while it slept. One that has listened
        LISTEN_AFTER_WAKE_MS since `heard_at` (its last report is that much later) has had its say."""
        modes = SLEEP_MODES + ("survival",)
        for r in self.conn.execute(
                "SELECT id, state, state_since, last_seen, sleep_until, power, power_mode FROM nodes "
                "WHERE power_mode IN (%s)" % ",".join("?" * len(modes)), modes):
            power = parse_power(r["power"])
            had_its_say = (r["last_seen"] or 0) - heard_at >= LISTEN_AFTER_WAKE_MS
            since = r["state_since"] or 0
            if r["state"] == "sleeping":
                # asleep, due back in time, and not overdue yet
                waiting = (bool(r["sleep_until"]) and not had_its_say and r["sleep_until"] <= deadline
                           and now <= wake_deadline(r["sleep_until"], power))
            elif r["state"] == "online":
                # just woke: give it time to hear the dog
                waiting = now - since < LISTEN_AFTER_WAKE_MS
            elif r["state"] in ("offline", "stale"):
                # an eco/night node whose sleep notice got lost on the way is probably just asleep
                waiting = (r["power_mode"] in SLEEP_MODES and bool(power.get("sleep_s"))
                           and not power.get("missed_wake") and not had_its_say
                           and now - since < _sleep_window_ms(power))
            else:
                waiting = False
            if waiting:
                return r["id"]
        return None

    def _wake_sleepers(self, minutes: int) -> None:
        if not self.wake:
            return
        for r in self.conn.execute("SELECT id FROM nodes WHERE power_mode IN (%s)" % ",".join("?" * len(SLEEP_MODES)),
                                   SLEEP_MODES).fetchall():
            try:
                self.wake(r["id"], minutes)
            except Exception:
                log.exception("could not ask %s to stay awake", r["id"])

    def _stand_down(self) -> None:
        """No dog missing or suspected any more: let the gateways go back to their eco/night sleeps."""
        if not self.suspect and not self.conn.execute("SELECT 1 FROM dog_presence WHERE state='missing'").fetchone():
            self._wake_sleepers(0)

    def _save(self, addr: str, **cols) -> None:
        sets = ", ".join(f"{k}=?" for k in cols)
        self.conn.execute(f"UPDATE dog_presence SET {sets} WHERE addr=?", (*cols.values(), addr))

    def _gateways_line(self) -> str:
        rows = self.conn.execute("SELECT state FROM nodes").fetchall()
        on = sum(1 for r in rows if r["state"] == "online")
        asleep = sum(1 for r in rows if r["state"] == "sleeping")
        return f"Gateways online: {on} of {len(rows)}" + (f", {asleep} asleep." if asleep else ".")

    # ---- the tick ----------------------------------------------------------------------

    def tick(self, now: int) -> list[Alert]:
        cfg = get_config(self.conn)
        out: list[Alert] = []
        reporting = self.conn.execute("SELECT count(*) FROM nodes WHERE state='online' AND last_seen > ?",
                                      (now - REPORTING_MS,)).fetchone()[0]
        if not reporting:
            out += self._blind(now, cfg)
        else:
            if self.blind_since is not None:
                if self.blind_alerted:
                    out.append(Alert("Watching the dogs again", f"Gateways are reporting again after "
                                     f"{fmt_dur(now - self.blind_since)}. The {fmt_dur(cfg['absent_after_s'] * 1000)} "
                                     f"countdown restarts now.", DEFAULT, ["white_check_mark"], "system"))
                self.blind_since, self.blind_alerted = None, False
            out += self._gateways(now, cfg)
            out += self._dogs(now, cfg)
        for a in out:
            log_alert(self.conn, a, now)
        return out

    def _blind(self, now: int, cfg: dict) -> list[Alert]:
        self.watch_from = now
        if self.blind_since is None:
            self.blind_since = now
        if not self.blind_alerted and now - self.blind_since >= cfg["gateway_after_s"] * 1000:
            self.blind_alerted = True
            return [Alert("Can't watch the dogs", f"No gateway has reported for {fmt_dur(now - self.blind_since)}, "
                          "so a dog leaving wouldn't be noticed. Check the gateways' power and Wi-Fi, and the server.",
                          HIGH, ["warning"], "system")]
        return []

    # ---- gateways ------------------------------------------------------------------------

    def _gateways(self, now: int, cfg: dict) -> list[Alert]:
        out = []
        for n in self.conn.execute("SELECT id, name, state, state_since, sleep_until, power, power_mode "
                                   "FROM nodes").fetchall():
            nid, label = n["id"], n["name"] or n["id"]
            power = parse_power(n["power"])
            out += self._battery(nid, label, n["power_mode"], power)
            # A sleeping node (night or low-battery mode) said when it will be back: that's not "offline".
            if n["state"] not in ("online", "sleeping"):
                after = cfg["gateway_after_s"] * 1000
                if n["power_mode"] in SLEEP_MODES and power.get("sleep_s") and not power.get("missed_wake"):
                    # An eco/night node whose sleep notice was lost (weak Wi-Fi: the broker then sends its
                    # "offline" last will) is most likely just asleep: alert only once it has missed a wake.
                    after = max(after, _sleep_window_ms(power))
                if nid not in self.gw_alerted and now - (n["state_since"] or now) >= after:
                    self.gw_alerted.add(nid)
                    if power.get("missed_wake") and n["sleep_until"]:
                        batt = f" The battery was at {power['batt_v']:.2f} V." if power.get("batt_v") else ""
                        out.append(Alert(f"Gateway {label} didn't wake up",
                                         f"It should have been back by {_hm(n['sleep_until'])}.{batt} Dogs near it may not "
                                         "be heard, and could be reported missing.", HIGH, ["warning"], "gateway",
                                         node_id=nid))
                    else:
                        out.append(Alert(f"Gateway {label} is offline",
                                         f"Not reporting since {_hm(n['state_since'] or now)}. Dogs near it may not be "
                                         "heard, and could be reported missing.", HIGH, ["warning"], "gateway",
                                         node_id=nid))
            elif nid in self.gw_alerted:
                self.gw_alerted.discard(nid)
                out.append(Alert(f"Gateway {label} is back", "Reporting again.", LOW, ["white_check_mark"],
                                 "gateway", node_id=nid))
        return out

    def _battery(self, nid: str, label: str, mode: str | None, power: dict) -> list[Alert]:
        """Survival mode (battery below the node's low_v) and its recovery (above ok_v)."""
        batt = f"{power['batt_v']:.2f} V" if power.get("batt_v") else "unknown"
        if mode == "survival" and nid not in self.low_alerted:
            self.low_alerted.add(nid)
            return [Alert(f"Gateway {label}: battery low",
                          f"Battery {batt}. To save power it now reports once an hour and sleeps in between, so dogs "
                          "near it are mostly not heard. It goes back to normal once the battery has recovered.",
                          HIGH, ["battery"], "gateway", node_id=nid)]
        if mode in ("full", "night", "eco") and nid in self.low_alerted:
            self.low_alerted.discard(nid)
            return [Alert(f"Gateway {label}: battery recovered", f"Battery {batt}. Reporting normally again.",
                          LOW, ["battery", "white_check_mark"], "gateway", node_id=nid)]
        return []

    # ---- dogs ----------------------------------------------------------------------------

    def _dogs(self, now: int, cfg: dict) -> list[Alert]:
        out = []
        dogs = self.conn.execute("SELECT g.addr, g.name, p.state, p.since, p.notified, p.reminders, p.walk_until, "
                                 "p.away_since FROM dogs g LEFT JOIN dog_presence p USING(addr)").fetchall()
        for d in dogs:
            last, node, rssi = self._last_heard(d["addr"])
            heard = _Heard(now - max(last or 0, self.watch_from), node,
                           f"Last heard {_hm(last)} by {self._node_label(node)} ({rssi} dBm)." if last
                           else "Never heard yet.")
            state = d["state"]
            if state is None:
                self.conn.execute("INSERT INTO dog_presence(addr, state, since, reminders) VALUES (?,?,?,0)",
                                  (d["addr"], "home", now))
                state = "home"
            step = {"home": self._dog_home, "missing": self._dog_missing, "walk": self._dog_walk}.get(state)
            if step:
                out += step(d, heard, now, cfg)
        return out

    def _dog_home(self, d, h: _Heard, now: int, cfg: dict) -> list[Alert]:
        addr, name = d["addr"], d["name"]
        absent_ms = cfg["absent_after_s"] * 1000
        if h.silent < absent_ms:
            if addr in self.suspect:     # heard again before any alert: let the gateways sleep again
                self.suspect.discard(addr)
                self._stand_down()
            return []
        heard_at = now - h.silent
        if (h.silent < absent_ms + HOLD_MAX_MS
                and self._waiting_gateway(heard_at, heard_at + absent_ms + HOLD_MAX_MS, now)):
            if addr not in self.suspect:
                # Suspected missing: keep the sleeping gateways awake from their next check-in, so they listen
                # continuously while the alert is held, and after it if it goes out.
                self.suspect.add(addr)
                self._wake_sleepers(MISSING_WAKE_MIN)
            return []                    # a sleeping gateway that may hear it hasn't checked in yet
        self.suspect.discard(addr)
        self._save(addr, state="missing", since=now, notified=now, reminders=0, away_since=heard_at)
        alert = Alert(f"{name} may have left the yard",
                      f"No gateway has heard {name} for {fmt_dur(h.silent)}. {h.where} {self._gateways_line()}",
                      URGENT, ["dog", "rotating_light"], "dog", addr=addr)
        self._wake_sleepers(MISSING_WAKE_MIN)
        return [alert]

    def _dog_missing(self, d, h: _Heard, now: int, cfg: dict) -> list[Alert]:
        addr, name = d["addr"], d["name"]
        gone = now - (d["away_since"] or d["since"])
        if self._heard_again(addr, now, d["away_since"] or d["since"]):
            self._save(addr, state="home", since=now, notified=None, reminders=0, away_since=None)
            alert = Alert(f"{name} is back", f"Heard again after {fmt_dur(gone)}, by {self._node_label(h.node)}.",
                          DEFAULT, ["dog", "white_check_mark"], "dog", addr=addr)
            self._stand_down()
            return [alert]
        if d["reminders"] < cfg["max_reminders"] and now - (d["notified"] or 0) >= cfg["remind_every_s"] * 1000:
            self._save(addr, notified=now, reminders=d["reminders"] + 1)
            self._wake_sleepers(MISSING_WAKE_MIN)
            return [Alert(f"{name} still not heard", f"{fmt_dur(gone)} now. {h.where}",
                          URGENT, ["dog", "rotating_light"], "dog", addr=addr)]
        return []

    def _dog_walk(self, d, h: _Heard, now: int, cfg: dict) -> list[Alert]:
        addr, name = d["addr"], d["name"]
        absent_ms = cfg["absent_after_s"] * 1000
        away = d["away_since"]
        if addr in self.suspect:         # muted while its alert was held: the gateways needn't stay awake for it
            self.suspect.discard(addr)
            self._stand_down()
        if away is None and h.silent >= absent_ms:
            away = now - h.silent
            self._save(addr, away_since=away)
        if away is not None and self._heard_again(addr, now, away):
            self._save(addr, state="home", since=now, walk_until=None, away_since=None, notified=None)
            title = f"{name} is back from the walk" if d["walk_until"] else f"{name} is home again"
            return [Alert(title, f"Heard by {self._node_label(h.node)}. Alerts are on again.", LOW, ["dog"], "dog",
                          addr=addr)]
        if d["walk_until"] and now >= d["walk_until"]:
            if h.silent >= absent_ms:
                self._save(addr, state="missing", since=now, notified=now, reminders=0, walk_until=None,
                           away_since=away or now - h.silent)
                return [Alert(f"{name} isn't back from the walk",
                              f"The walk time is up and no gateway has heard {name} for {fmt_dur(h.silent)}. "
                              f"{h.where}", URGENT, ["dog", "rotating_light"], "dog", addr=addr)]
            self._save(addr, state="home", since=now, walk_until=None, away_since=None)
        elif not d["walk_until"] and away is None and now - d["since"] >= AWAY_LEAVE_MS:
            self._save(addr, state="home", since=now)
            return [Alert(f"{name} is still at home", f"{name} was set to away but hasn't left. Alerts are on again.",
                          DEFAULT, ["dog"], "dog", addr=addr)]
        return []


def start_walk(conn: sqlite3.Connection, addr: str, now: int, minutes: int | None) -> dict:
    """Mute the dog for `minutes`, or with None ("away") until it is heard back home."""
    conn.execute("INSERT INTO dog_presence(addr, state, since, reminders, walk_until) VALUES (?,?,?,0,?) "
                 "ON CONFLICT(addr) DO UPDATE SET state='walk', since=excluded.since, walk_until=excluded.walk_until, "
                 "notified=NULL, reminders=0", (addr, "walk", now, None if minutes is None else now + minutes * 60_000))
    return presence_of(conn, addr)


def end_walk(conn: sqlite3.Connection, addr: str, now: int) -> dict:
    """Back to watching: the silence clock is the real one, so a dog that is still away alerts on the next tick."""
    conn.execute("UPDATE dog_presence SET state='home', since=?, walk_until=NULL, away_since=NULL, notified=NULL "
                 "WHERE addr=? AND state='walk'", (now, addr))
    return presence_of(conn, addr)


def presence_of(conn: sqlite3.Connection, addr: str) -> dict | None:
    r = conn.execute("SELECT state, since, walk_until, away_since FROM dog_presence WHERE addr=?", (addr,)).fetchone()
    return dict(r) if r else None

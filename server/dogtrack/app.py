"""FastAPI app + background tasks (MQTT consumer, periodic commit, maintenance, positions, presence watch).
For how the parts fit together, see docs/architecture.md."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import __version__, calibration, db, demo, maintenance, positioning, presence
from .api import router
from .brokeradmin import BrokerError, DynSec
from .collars import Collars
from .guard import ApiGuard
from .ingest import Ingest
from .mqttlink import MqttLink
from .nodeconfig import NodeConfigPusher
from .notify import Notifier
from .settings import Settings
from .util import now_ms

log = logging.getLogger("dogtrack")

QUEUE_MAX = 20_000


async def _consumer(app: FastAPI) -> None:
    st = app.state
    while True:
        topic, payload, retained, ts = await st.queue.get()
        try:
            st.ingest.handle(topic, payload, retained, ts)
        except Exception:                                   # never let one bad message stop ingest
            log.exception("ingest failed for %s", topic)


async def _flusher(app: FastAPI) -> None:
    while True:
        await asyncio.sleep(1)
        try:
            app.state.ingest.flush()
        except Exception:
            log.exception("commit failed")


async def _maintenance(app: FastAPI) -> None:
    st = app.state
    last_retention = 0.0
    while True:
        await asyncio.sleep(60)
        try:
            now = now_ms()
            st.ingest.check_stale(now)
            st.ingest.prune(now)
            maintenance.downsample(st.conn, now)
            if time.monotonic() - last_retention > 3600:
                maintenance.retention(st.conn, now, st.settings.raw_retention_days,
                                      st.settings.device_retention_days, st.ingest.forget_devices)
                last_retention = time.monotonic()
        except Exception:
            log.exception("maintenance failed")


async def _positioner(app: FastAPI) -> None:
    while True:
        await asyncio.sleep(positioning.ESTIMATE_EVERY_S)
        try:
            positioning.estimate(app.state.conn, now_ms(), app.state.maps)
        except Exception:
            log.exception("position estimate failed")


async def _watcher(app: FastAPI) -> None:
    st = app.state
    while True:
        await asyncio.sleep(presence.TICK_S)
        try:
            st.notifier.dispatch(st.watch.tick(now_ms()))
        except Exception:
            log.exception("presence watch failed")
        try:
            st.collars.tick(now_ms())
        except Exception:
            log.exception("collar check scheduler failed")


async def _ensure_server_role(dynsec: DynSec) -> None:
    try:
        await dynsec.ensure_server_role()
    except BrokerError as e:
        log.error("could not set up the server's broker role: %s", e)
        return
    try:
        nodes = await dynsec.ensure_node_acls()
        log.info("broker: node roles up to date (%s)", ", ".join(nodes) or "none")
    except BrokerError as e:
        log.error("could not update the node roles: %s", e)


def _finite(x):
    """NaN and infinity (which Python's JSON parser accepts) as strings, so an error can echo them back."""
    if isinstance(x, float) and not math.isfinite(x):
        return str(x)
    if isinstance(x, dict):
        return {k: _finite(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_finite(v) for v in x]
    return x


async def _validation_error(req: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(status_code=422, content={"detail": _finite(jsonable_encoder(exc.errors()))})


def _spawn(tasks: set[asyncio.Task], coro) -> asyncio.Task:
    t = asyncio.create_task(coro)
    tasks.add(t)
    t.add_done_callback(tasks.discard)
    return t


def create_app(settings: Settings | None = None, start_mqtt: bool = True) -> FastAPI:
    settings = settings or Settings.from_env()

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        st = app.state
        st.settings = settings
        st.started = time.monotonic()
        st.conn = db.connect(settings.db_path)
        st.queue = asyncio.Queue(QUEUE_MAX)
        st.maps = calibration.MapCache()
        st.background = set()                 # one-off tasks: keep a reference until they finish
        st.mqtt = None
        if start_mqtt and not settings.demo:
            st.mqtt = MqttLink(settings.mqtt_host, settings.mqtt_port, asyncio.get_running_loop(), st.queue,
                               settings.mqtt_user, settings.mqtt_pass)
        st.pusher = NodeConfigPusher(st.mqtt.publish) if (st.mqtt and settings.push_node_config) else None
        # With an MQTT account, the server is the broker's dynamic-security admin and manages node accounts.
        st.dynsec = DynSec(st.mqtt.publish, settings.mqtt_user) if (st.mqtt and settings.mqtt_user) else None
        if st.dynsec:
            st.mqtt.on_control = st.dynsec.on_response
            st.mqtt.on_connected = lambda: _spawn(st.background, _ensure_server_role(st.dynsec))
        st.ingest = Ingest(st.conn, st.pusher, st.mqtt.publish if st.mqtt else None)
        st.watch = presence.Watch(st.conn, now_ms())
        st.watch.wake = lambda node, minutes: st.ingest.request_stay_awake(node, minutes, now_ms())
        st.notifier = Notifier(st.conn, dry_run=settings.demo)
        st.collars = Collars(st.conn, st.mqtt.publish if st.mqtt else None, st.notifier.dispatch)
        st.ingest.on_gatt = st.collars.on_result
        loops = [_consumer, _flusher, _maintenance, _positioner, _watcher] + ([demo.run] if settings.demo else [])
        tasks = [asyncio.create_task(f(app)) for f in loops]
        if st.mqtt:
            st.mqtt.start()
        if settings.demo:
            log.info("dogtrack %s: DEMO mode (simulated gateways and dogs, no MQTT, alerts not pushed), db %s",
                     __version__, settings.db_path)
        else:
            log.info("dogtrack %s: db %s, mqtt %s:%d, node config v%s", __version__, settings.db_path,
                     settings.mqtt_host, settings.mqtt_port, st.pusher.desired["version"] if st.pusher else "-")
        try:
            yield
        finally:
            if st.mqtt:
                st.mqtt.stop()
            pending = tasks + list(st.background)
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await st.notifier.close()         # retries still waiting would otherwise write to a closed database
            st.ingest.flush()
            st.conn.execute("COMMIT")
            st.conn.close()

    app = FastAPI(title="dogtrack", version=__version__, lifespan=lifespan)
    app.add_middleware(ApiGuard, allowed_hosts=settings.allowed_hosts)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.include_router(router)

    @app.get("/")
    async def root():
        return {"service": "dogtrack", "version": __version__, "api": "/api/v1", "docs": "/docs"}

    return app

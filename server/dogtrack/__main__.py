"""python -m dogtrack [--demo]  (settings from DOGTRACK_* environment variables, see settings.py)

Runs two HTTP servers in one process: the full API on DOGTRACK_HTTP_PORT (8080, for the Cockpit page)
and the read-only view on DOGTRACK_PUBLIC_PORT (8090, the page for anyone on the LAN).

--demo runs a simulated yard with made-up gateways and dogs (no hardware or MQTT broker needed), with
its own database in the temp directory: open http://127.0.0.1:8090/ to see it."""
import asyncio
import contextlib
import logging
import os
import signal
import sys
import tempfile

import uvicorn

from .app import create_app
from .public import PublicApp
from .settings import Settings


class _Server(uvicorn.Server):
    """Leaves signal handling to main(), which stops both servers together."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


async def serve(s: Settings) -> None:
    app = create_app(s)
    common = dict(host=s.http_host, log_level=s.log_level.lower(), access_log=False)
    main = _Server(uvicorn.Config(app, port=s.http_port, **common))
    servers = [main]
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):          # (not on Windows)
            loop.add_signal_handler(sig, lambda: [setattr(x, "should_exit", True) for x in servers])

    tasks = [asyncio.create_task(main.serve())]
    if s.public_port:
        while not main.started and not tasks[0].done():          # database open before the view takes requests
            await asyncio.sleep(0.05)
        if main.started:
            public = _Server(uvicorn.Config(PublicApp(app, s.web_dir), port=s.public_port, lifespan="off",
                                            **{**common, "host": s.public_host or s.http_host}))
            servers.append(public)
            tasks.append(asyncio.create_task(public.serve()))
    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for x in servers:                                             # one stopped (or failed): stop the other
        x.should_exit = True
    await asyncio.gather(*tasks, return_exceptions=True)
    for t in done:
        t.result()


def main() -> None:
    if "--demo" in sys.argv[1:]:
        os.environ.setdefault("DOGTRACK_DEMO", "1")
        os.environ.setdefault("DOGTRACK_DB", os.path.join(tempfile.gettempdir(), "dogtrack-demo.db"))
    s = Settings.from_env()
    logging.basicConfig(level=s.log_level, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    asyncio.run(serve(s))


if __name__ == "__main__":
    main()

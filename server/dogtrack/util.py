"""Small helpers shared across the package."""
from __future__ import annotations

import time
from typing import Callable

# publish(topic, payload, retain, qos) -> whether it was handed to the broker. MqttLink.publish has this shape;
# Ingest, Collars, DynSec and NodeConfigPusher take one so tests can pass a fake.
Publish = Callable[[str, str, bool, int], bool]


def now_ms() -> int:
    """Wall-clock time in epoch milliseconds (the unit of every timestamp in the database)."""
    return int(time.time() * 1000)


def parse_version(v) -> tuple[int, ...]:
    """"0.4.1" or "0.4.1-dirty" -> (0, 4, 1). Anything unreadable compares lower than every real version."""
    try:
        return tuple(int(x) for x in str(v).split("-")[0].split("."))
    except ValueError:
        return (0,)


def version_str(v: tuple[int, ...]) -> str:
    return ".".join(str(x) for x in v)

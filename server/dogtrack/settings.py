"""Runtime settings, from DOGTRACK_* environment variables (Docker-friendly). See README.md for the list."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from .guard import DEFAULT_ALLOWED_HOSTS


def _env(name: str, default: str) -> str:
    return os.environ.get(f"DOGTRACK_{name}", default)


def _secret(name: str) -> str:
    """DOGTRACK_<name>, or the contents of the file named by DOGTRACK_<name>_FILE (Docker secrets)."""
    path = os.environ.get(f"DOGTRACK_{name}_FILE", "")
    if path:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    return _env(name, "")


def _flag(name: str, default: bool) -> bool:
    v = _env(name, "").strip().lower()
    return default if not v else v not in ("0", "false", "no", "off")


def _default_web_dir() -> str:
    """The page files next to the package in a source checkout (<repo>/cockpit), or "" when the package is
    installed elsewhere: the read-only view then serves only its API (see public.py)."""
    parents = Path(__file__).resolve().parents
    if len(parents) > 2 and (parents[2] / "cockpit").is_dir():
        return str(parents[2] / "cockpit")
    return ""


@dataclass(frozen=True)
class Settings:
    mqtt_host: str = "localhost"
    mqtt_port: int = 1883
    mqtt_user: str = ""
    mqtt_pass: str = ""
    # Broker address the nodes are given when they are adopted (they can't use a compose service name).
    node_mqtt_uri: str = ""
    node_subnet: str = ""             # where "find gateways" looks, e.g. 192.168.1.0/24
    db_path: str = "/data/dogtrack.db"
    # The full API has no login of its own (it sits behind Cockpit's): keep it on this machine unless a
    # container publishes it (a container sets 0.0.0.0 inside and publishes the port on 127.0.0.1 outside).
    http_host: str = "127.0.0.1"
    http_port: int = 8080
    # Host names the full API answers to (DNS-rebinding guard, see guard.py); "*" turns the check off.
    allowed_hosts: tuple[str, ...] = DEFAULT_ALLOWED_HOSTS
    public_port: int = 8090           # read-only page + GET API for the LAN; 0 turns it off
    public_host: str = ""             # where the read-only page listens ("" = same as http_host; 0.0.0.0 for the LAN)
    web_dir: str = ""                 # the page files (in a checkout: cockpit/), see public.py
    raw_retention_days: int = 7
    device_retention_days: int = 14   # forget BLE devices not heard for this long (not dogs or sensors)
    push_node_config: bool = True     # the server owns the nodes' track rules / timing
    log_level: str = "INFO"
    demo: bool = False                # simulated yard, gateways and dogs; no MQTT (demo.py)

    @classmethod
    def from_env(cls) -> "Settings":
        hosts = tuple(h.strip() for h in _env("ALLOWED_HOSTS", ",".join(cls.allowed_hosts)).split(",") if h.strip())
        return cls(
            mqtt_host=_env("MQTT_HOST", cls.mqtt_host),
            mqtt_port=int(_env("MQTT_PORT", str(cls.mqtt_port))),
            mqtt_user=_env("MQTT_USER", ""),
            mqtt_pass=_secret("MQTT_PASS"),
            node_mqtt_uri=_env("NODE_MQTT_URI", ""),
            node_subnet=_env("NODE_SUBNET", ""),
            db_path=_env("DB", cls.db_path),
            http_host=_env("HTTP_HOST", cls.http_host),
            http_port=int(_env("HTTP_PORT", str(cls.http_port))),
            allowed_hosts=hosts,
            public_port=int(_env("PUBLIC_PORT", str(cls.public_port))),
            public_host=_env("PUBLIC_HOST", ""),
            web_dir=_env("WEB_DIR", _default_web_dir()),
            raw_retention_days=int(_env("RAW_RETENTION_DAYS", str(cls.raw_retention_days))),
            device_retention_days=int(_env("DEVICE_RETENTION_DAYS", str(cls.device_retention_days))),
            push_node_config=_flag("PUSH_NODE_CONFIG", True),
            log_level=_env("LOG_LEVEL", cls.log_level).upper(),
            demo=_flag("DEMO", False),
        )

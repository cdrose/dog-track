"""MQTT connection. paho runs its own network thread; messages are handed to the asyncio loop
through a bounded queue, so everything else stays single-threaded."""
from __future__ import annotations

import asyncio
import logging
import os
import time

import paho.mqtt.client as mqtt

from .brokeradmin import RESPONSE as DYNSEC_RESPONSE

log = logging.getLogger("dogtrack.mqtt")

SUBSCRIPTIONS = [
    ("blegw/v1/+/status", 1),
    ("blegw/v1/+/telemetry", 0),
    ("blegw/v1/+/adv", 0),
    ("blegw/v1/+/census", 0),
    ("blegw/v1/+/cmd/result", 1),
    ("blegw/v1/+/gatt/evt", 1),
]


class MqttLink:
    def __init__(self, host: str, port: int, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue,
                 user: str = "", password: str = ""):
        self.host, self.port = host, port
        self.loop, self.queue = loop, queue
        self.connected = False
        self.connects = 0
        self.received = 0
        self.dropped = 0
        self.last_error = ""
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                  client_id=f"dogtrack-server-{os.getpid()}", clean_session=True)
        if user:
            self.client.username_pw_set(user, password or None)
        self.client.reconnect_delay_set(1, 30)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message
        # Hooks run on the asyncio loop: on_connected() after each (re)connect, on_control(payload) for
        # dynamic-security answers (those never go into the ingest queue).
        self.on_connected = None
        self.on_control = None

    # paho thread ----------------------------------------------------------------------
    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            self.last_error = f"connect refused: {reason_code}"
            log.error(self.last_error)
            return
        self.connected = True
        self.connects += 1
        self.last_error = ""
        log.info("connected to mqtt://%s:%d", self.host, self.port)
        client.subscribe(SUBSCRIPTIONS + ([(DYNSEC_RESPONSE, 1)] if self.on_control else []))
        if self.on_connected:
            self.loop.call_soon_threadsafe(self.on_connected)

    def _on_disconnect(self, client, userdata, flags, reason_code, properties):
        if self.connected:
            log.warning("disconnected from broker (%s)", reason_code)
        self.connected = False

    def _on_message(self, client, userdata, msg):
        if msg.topic == DYNSEC_RESPONSE:
            if self.on_control:
                self.loop.call_soon_threadsafe(self.on_control, msg.payload)
            return
        self.received += 1
        item = (msg.topic, msg.payload, bool(msg.retain), int(time.time() * 1000))
        self.loop.call_soon_threadsafe(self._enqueue, item)

    def _enqueue(self, item):           # runs on the asyncio loop
        try:
            self.queue.put_nowait(item)
        except asyncio.QueueFull:
            self.dropped += 1

    # API --------------------------------------------------------------------------------
    def start(self) -> None:
        self.client.connect_async(self.host, self.port, keepalive=30)
        self.client.loop_start()

    def stop(self) -> None:
        self.client.disconnect()
        self.client.loop_stop()

    def publish(self, topic: str, payload: str, retain: bool = False, qos: int = 1) -> bool:
        info = self.client.publish(topic, payload, qos=qos, retain=retain)
        ok = info.rc == mqtt.MQTT_ERR_SUCCESS
        if not topic.startswith("$CONTROL/"):        # dynsec commands can carry passwords: don't log them
            log.info("publish %s (%d B, retain=%s) %s", topic, len(payload), retain, "ok" if ok else f"failed rc={info.rc}")
        return ok

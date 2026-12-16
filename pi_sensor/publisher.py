"""MQTT transport with Paho-managed reconnect and a bounded QoS 1 queue."""
import json
import logging
from threading import Event

from .collector import TOPIC

LOG = logging.getLogger("petwash.pi")


class Publisher:
    def __init__(self, host, port, username, password, source):
        import paho.mqtt.client as mqtt

        self.mqtt = mqtt
        self.host = host
        self.port = port
        self.online = Event()
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                  protocol=mqtt.MQTTv311)
        self.client.user_data_set(source)
        if username:
            self.client.username_pw_set(username, password or None)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.reconnect_delay_set(min_delay=1, max_delay=30)
        self.client.max_queued_messages_set(8)

    def _on_connect(self, client, source, flags, reason, properties):
        if reason.is_failure:
            LOG.error("MQTT connection refused (%s): %s", source, reason)
            return
        self.online.set()
        LOG.info("MQTT connected (%s)", source)

    def _on_disconnect(self, client, source, flags, reason, properties):
        self.online.clear()
        LOG.info("MQTT disconnected (%s): %s", source, reason)

    def __enter__(self):
        self.client.connect_async(self.host, self.port, keepalive=20)
        self.client.loop_start()
        return self

    def __exit__(self, *args):
        self.client.disconnect()
        self.client.loop_stop()

    def publish(self, data, wait=False):
        if not self.online.is_set():
            LOG.warning("MQTT unavailable; skipped tank %s", data["tank_id"])
            return False
        info = self.client.publish(TOPIC, json.dumps(data, allow_nan=False),
                                   qos=1, retain=False)
        if info.rc != self.mqtt.MQTT_ERR_SUCCESS:
            LOG.warning("MQTT publish did not complete: %s", info.rc)
            return False
        if wait:
            info.wait_for_publish(timeout=5)
            return info.is_published()
        return True

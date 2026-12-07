"""
iot_rule.py
Stand-in for the AWS IoT topic rule of the calibration stack: MQTT messages of the local broker
become SQS messages of the local queue, enriched exactly as infra/main/iot.tf does:

    SELECT *, topic(2) AS device_id, topic(3) AS kind, timestamp() AS received_at
    FROM 'smart-gardening/+/+' WHERE topic(3) = 'readings' OR topic(3) = 'events'

Written by Diego Revilla on 07-12-2026
Copyright University of Deusto
"""

from __future__ import annotations

import json
import logging
import os
import time

import boto3
import paho.mqtt.client as mqtt


class TopicRule:
    """Forwards readings and events, as the IoT rule does; anything else is ignored."""

    TOPIC = "smart-gardening/+/+"
    KINDS = ("readings", "events")
    LOG = logging.getLogger("iot-rule")

    def __init__(self, broker: str, port: int, queue_url: str) -> None:
        self.queue_url = queue_url
        self.sqs = boto3.client("sqs", region_name=os.environ["AWS_REGION"])
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="iot-rule")
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
        self.client.connect(broker, port)

    def _on_connect(self, client, userdata, flags, reason_code, properties) -> None:
        client.subscribe(self.TOPIC, qos=1)
        self.LOG.info("forwarding %s to %s", self.TOPIC, self.queue_url)

    @classmethod
    def enrich(cls, topic: str, payload: bytes, now_ms: int) -> dict | None:
        """the SQS body the rule would send, or None when the rule does not match"""
        parts = topic.split("/")

        # the rule's WHERE clause
        if len(parts) != 3 or parts[2] not in cls.KINDS:
            return None

        # SELECT * needs a JSON object; IoT Core drops anything else
        try:
            body = json.loads(payload)
        except ValueError:
            return None

        if not isinstance(body, dict):
            return None

        return {**body, "device_id": parts[1], "kind": parts[2], "received_at": now_ms}

    def _on_message(self, client, userdata, message) -> None:
        body = self.enrich(message.topic, message.payload, int(time.time() * 1000))

        if body is None:
            self.LOG.warning("dropped %s (not matched by the rule)", message.topic)
            return

        self.sqs.send_message(QueueUrl=self.queue_url, MessageBody=json.dumps(body))
        self.LOG.info("%s -> queue", message.topic)

    def run(self) -> None:
        self.client.loop_forever()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    TopicRule(os.environ["MQTT_HOST"], int(os.environ.get("MQTT_PORT", "1883")), os.environ["QUEUE_URL"]).run()

"""Irrigation commands (docs/contracts/commands.schema.json) and their MQTT publisher."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from .timeutil import format_utc

COMMAND_TTL = timedelta(minutes=10)


def topic(device_id: str) -> str:
    return f"smart-gardening/{device_id}/commands"


def build_command(command_id: str, zone: str, duration_s: int, now: datetime) -> dict[str, Any]:
    now = now.replace(microsecond=0)
    return {
        "schema_version": 1,
        "command_id": command_id,
        "action": "irrigate",
        "zone": zone,
        "duration_s": duration_s,
        "issued_at": format_utc(now),
        "expires_at": format_utc(now + COMMAND_TTL),
    }


class IotPublisher:
    """Publishes on AWS IoT Core with boto3 `iot-data` (QoS 1), using the EC2 instance role."""

    def __init__(self, client: Any):
        self._client = client

    def publish(self, device_id: str, payload: bytes) -> None:
        self._client.publish(topic=topic(device_id), qos=1, payload=payload)

"""UTC timestamps in the contract's format (docs/contracts: ISO 8601 with a trailing Z)."""

from __future__ import annotations

import threading
from datetime import datetime, timezone


def format_utc(value: datetime) -> str:
    value = value.astimezone(timezone.utc)
    pattern = "%Y-%m-%dT%H:%M:%S.%fZ" if value.microsecond else "%Y-%m-%dT%H:%M:%SZ"
    return value.strftime(pattern)


def parse_utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


class Clock:
    """Wall clock plus an interruptible wait: SIGTERM sets `stop` and every wait returns at once."""

    def __init__(self, stop: threading.Event | None = None):
        self.stop = stop or threading.Event()

    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def wait(self, seconds: float) -> bool:
        """Sleep up to `seconds`. Returns True if the service is stopping."""
        return self.stop.wait(max(0.0, seconds))

    @property
    def stopping(self) -> bool:
        return self.stop.is_set()

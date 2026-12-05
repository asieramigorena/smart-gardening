"""PostgreSQL access (user `app`). Schema: DB/README.md.

One connection in autocommit mode, shared by the main loop and the schedule threads behind a
lock. A lost connection is closed and reopened on the next call.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime
from decimal import Decimal
from typing import Any, Callable

import psycopg
from psycopg.rows import dict_row

log = logging.getLogger(__name__)

# Devices with a zone, except the test-only zone of tools/e2e_check (it has no valve).
SELECT_DEVICES = """
SELECT id AS device_id, zone_id
FROM devices
WHERE zone_id IS NOT NULL AND zone_id <> 'e2e-test'
ORDER BY zone_id, id
"""

# The most recent readings first, so LIMIT keeps the newest ones.
SELECT_READINGS = """
SELECT ts, soil_moisture_raw, soil_moisture, light, air_temp, air_humidity
FROM readings
WHERE device_id = %(device_id)s AND zone_id = %(zone)s AND ts >= %(since)s AND ts <= %(until)s
ORDER BY ts DESC
LIMIT %(limit)s
"""

# Valve openings of the zone: started_at from irrigation_started, duration_s from the
# irrigation_finished of the same command (the planned duration while it is still open).
SELECT_OPENINGS = """
SELECT s.ts AS started_at, COALESCE(f.duration_s, s.duration_s) AS duration_s
FROM irrigation_events s
JOIN devices d ON d.id = s.device_id
LEFT JOIN irrigation_events f ON f.command_id = s.command_id AND f.type = 'irrigation_finished'
WHERE s.type = 'irrigation_started' AND d.zone_id = %(zone)s
  AND s.ts >= %(since)s AND s.ts <= %(until)s
  AND COALESCE(f.duration_s, s.duration_s) IS NOT NULL
ORDER BY s.ts DESC
LIMIT %(limit)s
"""

# An opening of the zone that started recently and has not reported irrigation_finished.
# A command_rejected does not end it: for a command that started, it can only be a QoS 1
# redelivery answered with reason "duplicate", and the valve is still open.
SELECT_RUNNING = """
SELECT s.command_id::text AS command_id, s.device_id, s.ts AS started_at, s.duration_s
FROM irrigation_events s
JOIN devices d ON d.id = s.device_id
WHERE s.type = 'irrigation_started' AND d.zone_id = %(zone)s AND s.ts >= %(since)s
  AND NOT EXISTS (
    SELECT 1 FROM irrigation_events f
    WHERE f.command_id = s.command_id AND f.type = 'irrigation_finished'
  )
ORDER BY s.ts DESC
LIMIT 1
"""

INSERT_DECISION = """
INSERT INTO decisions (zone_id, decided_at, irrigate, duration_s, water_l, reason, model_version, command_id)
VALUES (%(zone_id)s, %(decided_at)s, %(irrigate)s, %(duration_s)s, %(water_l)s, %(reason)s,
        %(model_version)s, %(command_id)s)
RETURNING id::text
"""

SELECT_COMMAND_EVENTS = """
SELECT type, duration_s, reason
FROM irrigation_events
WHERE command_id = %(command_id)s
"""


class StoreError(Exception):
    """The database could not be reached or refused the statement."""


def _plain(value: Any) -> Any:
    """numeric columns come back as Decimal; the JSON request needs plain numbers."""
    return float(value) if isinstance(value, Decimal) else value


class Store:
    def __init__(self, connect: Callable[[], psycopg.Connection]):
        self._connect = connect
        self._conn: psycopg.Connection | None = None
        self._lock = threading.Lock()

    def close(self) -> None:
        with self._lock:
            self._close()

    def _close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except psycopg.Error:
                pass
            self._conn = None

    def _query(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        with self._lock:
            try:
                if self._conn is None or self._conn.closed:
                    self._conn = self._connect()
                with self._conn.cursor(row_factory=dict_row) as cur:
                    cur.execute(sql, params)
                    rows = cur.fetchall() if cur.description else []
            except psycopg.OperationalError as exc:
                self._close()
                raise StoreError(f"database unavailable: {str(exc).strip()}") from exc
            except psycopg.Error as exc:
                raise StoreError(f"database error: {str(exc).strip()}") from exc
        return [{key: _plain(value) for key, value in row.items()} for row in rows]

    # --- queries ---------------------------------------------------------------------------

    def devices(self) -> list[dict[str, Any]]:
        return self._query(SELECT_DEVICES)

    def readings(self, device_id: str, zone: str, since: datetime, until: datetime, limit: int) -> list[dict[str, Any]]:
        return self._query(
            SELECT_READINGS, {"device_id": device_id, "zone": zone, "since": since, "until": until, "limit": limit}
        )

    def openings(self, zone: str, since: datetime, until: datetime, limit: int) -> list[dict[str, Any]]:
        return self._query(SELECT_OPENINGS, {"zone": zone, "since": since, "until": until, "limit": limit})

    def running_irrigation(self, zone: str, since: datetime) -> dict[str, Any] | None:
        rows = self._query(SELECT_RUNNING, {"zone": zone, "since": since})
        return rows[0] if rows else None

    def insert_decision(self, row: dict[str, Any]) -> str:
        return self._query(INSERT_DECISION, row)[0]["id"]

    def command_events(self, command_id: str) -> dict[str, dict[str, Any]]:
        """The events the device reported for one command, by type."""
        rows = self._query(SELECT_COMMAND_EVENTS, {"command_id": command_id})
        return {row["type"]: row for row in rows}

"""Build the body of POST /v1/decisions (docs/contracts/decision_request.schema.json)."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Iterable

from .timeutil import format_utc

WINDOW = timedelta(hours=72)
MAX_READINGS = 1000          # decision_request.schema.json: readings.maxItems
MAX_OPENINGS = 500           # decision_request.schema.json: valve_openings.maxItems
OPTIONAL_FIELDS = ("soil_moisture", "light", "air_temp", "air_humidity")


def window(decide_at: datetime) -> tuple[datetime, datetime]:
    """The instants a request may contain: the 72 h up to and including decide_at."""
    return decide_at - WINDOW, decide_at


def build_request(
    zone: str,
    device_id: str,
    decide_at: datetime,
    readings: Iterable[dict[str, Any]],
    openings: Iterable[dict[str, Any]],
) -> dict[str, Any] | None:
    """The request for one node, or None if it has no reading in the window.

    `readings` and `openings` are rows of the store (any order). Rows outside the window are
    dropped, readings are deduplicated by ts and only the newest 1000 are kept. soil_moisture_raw
    is always sent (null when the probe failed); the other sensors are left out when NULL.
    """
    since, until = window(decide_at)

    newest_first = sorted((r for r in readings if since <= r["ts"] <= until), key=lambda r: r["ts"], reverse=True)
    kept: dict[datetime, dict[str, Any]] = {}
    for row in newest_first:
        if row["ts"] not in kept:
            kept[row["ts"]] = row
        if len(kept) == MAX_READINGS:
            break
    if not kept:
        return None

    body_readings = []
    for ts in sorted(kept):
        row = kept[ts]
        raw = row["soil_moisture_raw"]
        reading: dict[str, Any] = {"ts": format_utc(ts), "soil_moisture_raw": None if raw is None else int(raw)}
        for field in OPTIONAL_FIELDS:
            if row.get(field) is not None:
                reading[field] = float(row[field])
        body_readings.append(reading)

    in_window = sorted((o for o in openings if since <= o["started_at"] <= until), key=lambda o: o["started_at"])
    body_openings = [
        {"started_at": format_utc(o["started_at"]), "duration_s": int(o["duration_s"])}
        for o in in_window[-MAX_OPENINGS:]
    ]

    return {
        "schema_version": 1,
        "zone": zone,
        "device_id": device_id,
        "decide_at": format_utc(decide_at),
        "readings": body_readings,
        "valve_openings": body_openings,
    }

"""
weather.py
The live forecast for a zone, cached in memory: every zone asks once an hour, so a call per request
would only repeat the same answer. The cache is not state about any client: losing it costs one call.

Written by Diego Revilla on 04-12-2026
Copyright University of Deusto
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

import numpy as np
import pandas as pd

from connectors import OpenMeteoDataset
from core import Metadata

LOG = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class WeatherWindow:
    """Hourly weather around one decision: past hours as modelled, the rest as forecast."""

    hourly: pd.DataFrame
    fetched_at: pd.Timestamp

    RAIN, PROBABILITY, ET0 = "precipitation", "precipitation_probability", "et0_fao_evapotranspiration"

    def _after(self, t: pd.Timestamp, hours: int) -> pd.DataFrame:
        """the hours ending in (t, t + hours]"""
        return self.hourly[(self.hourly.index > t) & (self.hourly.index <= t + pd.Timedelta(hours=hours))]

    def total(self, column: str, t: pd.Timestamp, hours: int) -> float:
        """sum over the next hours; NaN when the forecast does not reach that far"""
        rows = self._after(t, hours)[column]

        return float(rows.sum()) if len(rows) == hours and rows.notna().all() else float("nan")

    def maximum(self, column: str, t: pd.Timestamp, hours: int) -> float | None:
        rows = self._after(t, hours)[column].dropna()

        return float(rows.max()) if len(rows) else None

    def between(self, column: str, start: pd.Timestamp, end: pd.Timestamp) -> pd.Series:
        """the hours ending in (start, end]"""
        return self.hourly.loc[(self.hourly.index > start) & (self.hourly.index <= end), column]

    def last_hour(self, column: str, t: pd.Timestamp) -> float:
        value = self.hourly[column].get(t, np.nan)

        return float(value) if np.isfinite(value) else 0.0


class WeatherCache:
    """Live Open-Meteo weather per rounded location, kept for ttl_s seconds."""

    def __init__(self, source: OpenMeteoDataset | None = None) -> None:
        self.meta = Metadata.load(__file__, "service")["weather"]
        self.source = source or OpenMeteoDataset()
        self._entries: dict[tuple[float, float], WeatherWindow] = {}
        self._lock = threading.Lock()

    def get(self, lat: float, lon: float) -> WeatherWindow | None:
        """the cached window, a fresh one, or None when Open-Meteo is unreachable"""
        key = (round(lat, self.meta["coordinate_decimals"]), round(lon, self.meta["coordinate_decimals"]))

        with self._lock:
            entry = self._entries.get(key)

            # reuse an answer younger than the time to live
            if entry is not None and time.time() - entry.fetched_at.timestamp() < self.meta["ttl_s"]:
                return entry

            try:
                hourly = self.source.live(lat, lon, past_days=self.meta["past_days"], forecast_days=self.meta["forecast_days"])
            except Exception as exc:
                LOG.warning("weather unavailable for %s: %s", key, exc)
                return entry

            self._entries[key] = WeatherWindow(hourly, pd.Timestamp.now(tz="UTC").floor("s"))

            return self._entries[key]

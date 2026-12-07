"""
open_meteo.py
Connection for the Open-Meteo API

Written by Diego Revilla on 29-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pandas as pd

from core import Environment, Metadata

from .utils import HTTPUtils


class OpenMeteoDataset:
    """A dataset containing weather data from the Open-Meteo API, cached one file per request."""

    ARCHIVE_URL_VARIABLE = "ARCHIVE_URL"
    PREVIOUS_RUNS_URL_VARIABLE = "PREVIOUS_RUNS_URL"
    FORECAST_URL_VARIABLE = "FORECAST_URL"
    CACHE_DIR_VARIABLE = "OPEN_METEO_CACHE_DIR"
    OBSERVED, ISSUED = "observed", "issued"

    def __init__(self, cache_dir: Path | None = None) -> None:
        self.archive_url = Environment.require(self.ARCHIVE_URL_VARIABLE)
        self.previous_runs_url = Environment.require(self.PREVIOUS_RUNS_URL_VARIABLE)
        self.forecast_url = Environment.require(self.FORECAST_URL_VARIABLE)
        self.cache_dir = cache_dir or Environment.path(self.CACHE_DIR_VARIABLE)
        self.meta = Metadata.load(__file__, "open_meteo")
        self.observed_variables: list[str] = self.meta["observed_variables"]
        self.forecast_variables: list[str] = self.meta["forecast_variables"]
        self.observed_prefix: str = self.meta["observed_prefix"]
        self.forecast_prefix: str = self.meta["forecast_prefix"]

    def _cache_path(self, kind: str, params: dict) -> Path:
        """One file per source, point, date range and set of variables"""

        variables = hashlib.sha1(params["hourly"].encode()).hexdigest()[:8]

        return self.cache_dir / self.meta["cache_file"].format(kind=kind, lat=params["latitude"], lon=params["longitude"],
                                                               start=params["start_date"], end=params["end_date"],
                                                               variables=variables)

    def _fetch_hourly(self, url: str, kind: str, params: dict) -> pd.DataFrame:
        """Fetches for a single year, reusing a cached copy"""

        dest = self._cache_path(kind, params)

        # if already downloaded, skip it
        if dest.exists():
            return pd.read_parquet(dest)

        payload = HTTPUtils.get(url, params={**params, **self.meta["units"]}).json()
        hourly = payload["hourly"]
        index = pd.DatetimeIndex(pd.to_datetime(hourly.pop("time"), utc=True), name="time")
        df = pd.DataFrame(hourly, index=index).astype(float)
        df.attrs = {"latitude": payload["latitude"], "longitude": payload["longitude"]}
        dest.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(dest)

        return df

    @staticmethod
    def _yearly_chunks(start, end) -> list[tuple[str, str]]:
        """(first, last) ISO dates of each calendar year between start and end."""

        start, end = pd.Timestamp(start), pd.Timestamp(end)

        # one chunk per calendar year keeps each answer small
        return [(max(start, pd.Timestamp(year, 1, 1)).date().isoformat(), min(end, pd.Timestamp(year, 12, 31)).date().isoformat())
                for year in range(start.year, end.year + 1)]

    def _fetch(self, url: str, kind: str, lat: float, lon: float, start, end, hourly: str) -> pd.DataFrame:
        """Fetches for a point and date range, reusing cached copies of each year."""

        frames = [self._fetch_hourly(url, kind, {"latitude": lat, "longitude": lon, "start_date": s, "end_date": e,
                                                 "hourly": hourly})
                  for s, e in self._yearly_chunks(start, end)]
        df = pd.concat(frames).sort_index()
        df.attrs = frames[-1].attrs

        return df

    def observed(self, lat: float, lon: float, start, end, variables: list[str] | None = None) -> pd.DataFrame:
        """returns the observed weather for an interval of time"""

        return self._fetch(self.archive_url, self.OBSERVED, lat, lon, start, end, ",".join(variables or self.observed_variables))

    def forecast_as_issued(self, lat: float, lon: float, start, end, variables: list[str] | None = None,
                           lead_days: tuple[int, ...] = (1, 2, 3)) -> pd.DataFrame:
        """For forecasting, we use the open meteos archive of past forecast runs"""
        meta = self.meta
        hourly = ",".join(f"{v}{meta['previous_run_suffix']}{n}" for v in variables or self.forecast_variables
                          for n in lead_days)
        df = self._fetch(self.previous_runs_url, self.ISSUED, lat, lon, start, end, hourly)

        return df.rename(columns=lambda c: c.replace(meta["previous_run_suffix"], meta["lead_suffix"]) + meta["lead_unit"])

    def live(self, lat: float, lon: float, past_days: int = 3, forecast_days: int = 3) -> pd.DataFrame:
        """the current forecast, with the model's last past_days of weather before it (not cached: it changes hourly)"""

        payload = HTTPUtils.get(self.forecast_url, params={"latitude": lat, "longitude": lon, "past_days": past_days,
                                                           "forecast_days": forecast_days,
                                                           "hourly": ",".join(self.meta["live_variables"]),
                                                           **self.meta["units"]}).json()

        # an error answer has a reason instead of the hourly block
        if "hourly" not in payload:
            raise HTTPUtils.HTTPRuntimeError(f"Open-Meteo forecast failed: {payload.get('reason', payload)}")

        hourly = payload["hourly"]
        index = pd.DatetimeIndex(pd.to_datetime(hourly.pop("time"), utc=True), name="time")

        return pd.DataFrame(hourly, index=index).astype(float)

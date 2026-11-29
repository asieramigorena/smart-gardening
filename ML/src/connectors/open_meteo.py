"""
open_meteo.py
Connecting handlers for the Open-Meteo API: observed ET₀ from the reanalysis and forecasts as issued.

Written by Diego Revilla on 12-04-2026
Copyright University of Deusto
"""

from __future__ import annotations

import time
from http import HTTPStatus

import pandas as pd

from core import Environment, Metadata

from .utils import HTTPUtils


class OpenMeteoError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code

    def __str__(self) -> str:
        if self.status_code is not None:
            return f"Open-Meteo request failed (HTTP {self.status_code}): {self.args[0]}"
        return f"Open-Meteo request failed: {self.args[0]}"


class OpenMeteoDataset:
    """A dataset containing weather data from the Open-Meteo API."""

    META = Metadata.load(__file__, "open_meteo")
    OBSERVED_VARIABLES: list[str] = META["observed_variables"]
    FORECAST_VARIABLES: list[str] = META["forecast_variables"]
    OBSERVED_PREFIX = "om_"         # reanalysis columns in joined tables
    FORECAST_PREFIX = "fc_"         # as-issued forecast columns in joined tables
    JSON_RETRIES = 4
    JSON_RETRY_WAIT_S = 5

    def __init__(self) -> None:
        self.archive_url = Environment.require("ARCHIVE_URL")
        self.previous_runs_url = Environment.require("PREVIOUS_RUNS_URL")

    @staticmethod
    def _check(resp, payload) -> None:
        """Raises an OpenMeteoError for an HTTP error or an error payload."""

        # an error answer carries a reason
        if resp.status_code != HTTPStatus.OK or payload.get("error"):
            raise OpenMeteoError(payload.get("reason") or resp.reason, resp.status_code)

    def _fetch_hourly(self, url: str, params: dict) -> pd.DataFrame:
        """One hourly request, indexed by UTC time, with the point's position in attrs."""
        params = {**params, **self.META["units"]}
        payload = None

        # gateways sometimes answer a long request with a non-JSON error page: retry those
        for attempt in range(self.JSON_RETRIES):
            resp = HTTPUtils.get(url, params=params, timeout=180)

            try:
                payload = resp.json()
                break
            except ValueError:
                time.sleep(self.JSON_RETRY_WAIT_S * (attempt + 1))

        # still no JSON after every retry
        if payload is None:
            raise OpenMeteoError(f"no JSON in the answer for {url}", resp.status_code)

        self._check(resp, payload)
        hourly = payload["hourly"]
        index = pd.DatetimeIndex(pd.to_datetime(hourly.pop("time"), utc=True), name="time")
        df = pd.DataFrame(hourly, index=index).astype(float)
        df.attrs = {"latitude": payload["latitude"], "longitude": payload["longitude"],
                    "elevation": payload.get("elevation")}

        return df

    @staticmethod
    def _yearly_chunks(start, end):
        """(first, last) ISO dates of each calendar year between start and end."""
        start, end = pd.Timestamp(start), pd.Timestamp(end)

        # one chunk per calendar year keeps each answer small
        for year in range(start.year, end.year + 1):
            yield (max(start, pd.Timestamp(year, 1, 1)).date().isoformat(),
                   min(end, pd.Timestamp(year, 12, 31)).date().isoformat())

    def observed(self, lat: float, lon: float, start, end, variables: list[str] | None = None) -> pd.DataFrame:
        """Observed past weather from the ERA5-based archive (about 5 days behind real time).
        A gridded model product, not a station: use it for variables a station lacks."""
        hourly = ",".join(variables or self.OBSERVED_VARIABLES)
        frames = [self._fetch_hourly(self.archive_url, {"latitude": lat, "longitude": lon, "start_date": s,
                                                        "end_date": e, "hourly": hourly})
                  for s, e in self._yearly_chunks(start, end)]

        return pd.concat(frames).sort_index()

    def forecast_as_issued(self, lat: float, lon: float, start, end, variables: list[str] | None = None,
                           lead_days: tuple[int, ...] = (1, 2, 3)) -> pd.DataFrame:
        """Archived forecasts as issued N days ahead, as columns <variable>_lead<N>d."""
        meta = self.META
        hourly = ",".join(f"{v}{meta['previous_run_suffix']}{n}" for v in variables or self.FORECAST_VARIABLES
                          for n in lead_days)
        frames = [self._fetch_hourly(self.previous_runs_url, {"latitude": lat, "longitude": lon, "start_date": s,
                                                              "end_date": e, "hourly": hourly})
                  for s, e in self._yearly_chunks(start, end)]
        df = pd.concat(frames).sort_index()

        return df.rename(columns=lambda c: c.replace(meta["previous_run_suffix"], meta["lead_suffix"]) + meta["lead_unit"])

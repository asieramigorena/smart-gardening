"""
open_meteo.py
Connecting handlers for the Open-Meteo API, including observed weather, as-issued forecasts, and terrain elevation.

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


class OpenMeteoDataset():
    """A dataset containing weather data from the Open-Meteo API."""

    META = Metadata.load(__file__, "open_meteo")
    OBSERVED_VARIABLES: list[str] = META["observed_variables"]
    FORECAST_VARIABLES: list[str] = META["forecast_variables"]
    GRID_VARIABLES: list[str] = META["grid_variables"]

    ARCHIVE_URL_VARIABLE = "ARCHIVE_URL"
    PREVIOUS_RUNS_URL_VARIABLE = "PREVIOUS_RUNS_URL"
    FORECAST_URL_VARIABLE = "FORECAST_URL"
    ELEVATION_URL_VARIABLE = "ELEVATION_URL"

    JSON_RETRIES = 4                # gateways sometimes answer a long request with a non-JSON error page
    JSON_RETRY_WAIT_S = 5

    @staticmethod
    def _check(resp, payload) -> None:
        """Raises an OpenMeteoError for an HTTP error or an error payload."""

        # Grid requests answer with a list of points; only a single dict can carry an error
        failed = isinstance(payload, dict) and payload.get("error")
        if resp.status_code != HTTPStatus.OK or failed:
            reason = payload.get("reason") if isinstance(payload, dict) else None
            raise OpenMeteoError(reason or resp.reason, resp.status_code)

    @staticmethod
    def _fetch_hourly(url: str, params: dict) -> pd.DataFrame:
        """One hourly request, as a frame indexed by UTC time with the point's position in attrs."""

        params = {**params, **OpenMeteoDataset.META["units"]}
        payload = None

        # Retry the request while the answer is not JSON
        for attempt in range(OpenMeteoDataset.JSON_RETRIES):
            resp = HTTPUtils.get(url, params=params, timeout=180)
            try:
                payload = resp.json()
                break
            except ValueError:
                time.sleep(OpenMeteoDataset.JSON_RETRY_WAIT_S * (attempt + 1))

        if payload is None:
            raise OpenMeteoError(f"no JSON in the answer for {url}", resp.status_code)
        OpenMeteoDataset._check(resp, payload)

        # The hourly block becomes the frame, indexed by its time column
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

        for year in range(start.year, end.year + 1):
            yield (max(start, pd.Timestamp(year, 1, 1)).date().isoformat(),
                   min(end, pd.Timestamp(year, 12, 31)).date().isoformat())

    @staticmethod
    def observed(lat: float, lon: float, start, end, variables: list[str] | None = None) -> pd.DataFrame:
        """Observed past weather from the ERA5-based archive (about 5 days behind
        real time). This is a gridded model product, not a station measurement:
        use it to fill variables a station lacks (wind, pressure, ET0)."""

        variables = variables or OpenMeteoDataset.OBSERVED_VARIABLES
        url = Environment.require(OpenMeteoDataset.ARCHIVE_URL_VARIABLE)

        # One request per calendar year keeps each answer small
        frames = [
            OpenMeteoDataset._fetch_hourly(url, {"latitude": lat, "longitude": lon, "start_date": s,
                                                 "end_date": e, "hourly": ",".join(variables)})
            for s, e in OpenMeteoDataset._yearly_chunks(start, end)
        ]
        return pd.concat(frames).sort_index()

    @staticmethod
    def forecast_as_issued(lat: float, lon: float, start, end, variables: list[str] | None = None,
                           lead_days: tuple[int, ...] = (1, 2, 3)) -> pd.DataFrame:
        """Archived forecasts as they were issued N days ahead, as columns <variable>_lead<N>d."""

        meta = OpenMeteoDataset.META
        variables = variables or OpenMeteoDataset.FORECAST_VARIABLES
        requested = [f"{v}{meta['previous_run_suffix']}{n}" for v in variables for n in lead_days]
        url = Environment.require(OpenMeteoDataset.PREVIOUS_RUNS_URL_VARIABLE)

        # One request per calendar year, like the observed archive
        frames = [
            OpenMeteoDataset._fetch_hourly(url, {"latitude": lat, "longitude": lon, "start_date": s,
                                                 "end_date": e, "hourly": ",".join(requested)})
            for s, e in OpenMeteoDataset._yearly_chunks(start, end)
        ]
        df = pd.concat(frames).sort_index()

        # <variable>_previous_dayN becomes <variable>_leadNd, the convention ForecastView reads
        return df.rename(columns=lambda c: c.replace(meta["previous_run_suffix"], meta["lead_suffix"]) + meta["lead_unit"])

    @staticmethod
    def forecast(lat: float, lon: float, days: int = 7, past_days: int = 0,
                 variables: list[str] | None = None) -> pd.DataFrame:
        """Live hourly forecast for the next ``days`` days (up to 16)."""

        variables = variables or OpenMeteoDataset.FORECAST_VARIABLES
        return OpenMeteoDataset._fetch_hourly(Environment.require(OpenMeteoDataset.FORECAST_URL_VARIABLE),
                                              {"latitude": lat, "longitude": lon, "forecast_days": days,
                                               "past_days": past_days, "hourly": ",".join(variables)})

    @staticmethod
    def elevation(lats: list[float], lons: list[float]) -> list[float]:
        """Terrain height in metres (Copernicus 90 m DEM) for paired coordinates."""

        batch = OpenMeteoDataset.META["elevation_batch"]
        url = Environment.require(OpenMeteoDataset.ELEVATION_URL_VARIABLE)
        out: list[float] = []

        # The endpoint takes a limited number of points per request
        for i in range(0, len(lats), batch):
            resp = HTTPUtils.get(url, params={
                "latitude": ",".join(f"{v:.4f}" for v in lats[i:i + batch]),
                "longitude": ",".join(f"{v:.4f}" for v in lons[i:i + batch]),
            })
            payload = resp.json()
            OpenMeteoDataset._check(resp, payload)
            out.extend(payload["elevation"])

        return out

    @staticmethod
    def forecast_grid(lats: list[float], lons: list[float], days: int = 7,
                      variables: list[str] | None = None, past_days: int = 0,
                      chunk: int = 40, pause: float = 6.0) -> pd.DataFrame:
        """Live hourly forecast for many points at once (paired coordinates).
        Returns a long frame with columns latitude, longitude, time and one
        column per variable; latitude and longitude are the requested values.
        Requests are paced to stay inside the free tier's per-minute limit."""

        variables = variables or OpenMeteoDataset.GRID_VARIABLES
        url = Environment.require(OpenMeteoDataset.FORECAST_URL_VARIABLE)
        frames = []

        # For every chunk of points, paced after the first
        for i in range(0, len(lats), chunk):
            if i:
                time.sleep(pause)

            # Ask for the whole chunk in one request
            chunk_lats, chunk_lons = lats[i:i + chunk], lons[i:i + chunk]
            resp = HTTPUtils.get(url, params={
                "latitude": ",".join(f"{v:.4f}" for v in chunk_lats),
                "longitude": ",".join(f"{v:.4f}" for v in chunk_lons),
                "forecast_days": days, "past_days": past_days, "hourly": ",".join(variables),
                **OpenMeteoDataset.META["units"],
            }, timeout=120)
            payload = resp.json()
            OpenMeteoDataset._check(resp, payload)

            # One point answers with a dict, several with a list; label each with the requested position
            points = payload if isinstance(payload, list) else [payload]
            for lat, lon, point in zip(chunk_lats, chunk_lons, points):
                frame = pd.DataFrame(point["hourly"])
                frame["time"] = pd.to_datetime(frame["time"], utc=True)
                frame.insert(0, "longitude", lon)
                frame.insert(0, "latitude", lat)
                frames.append(frame)

        return pd.concat(frames, ignore_index=True)

"""
aemet.py
Connecting handlers for the AEMET API

Written by Diego Revilla on 12-04-2026
Copyright University of Deusto
"""

from __future__ import annotations

import json

import pandas as pd

from core import Environment, Metadata

from .utils import HTTPUtils


class AemetDataset:
    """Municipal hourly forecasts and station observations from AEMET OpenData."""

    class AemetError(RuntimeError):
        """Raised when AEMET answers with an error envelope."""

    META = Metadata.load(__file__, "aemet")
    URL_VARIABLE = "AEMET_URL"
    KEY_VARIABLE = "AEMET_KEY"
    MUNICIPALITY_VARIABLE = "MUNICIPALITY"
    STATION_VARIABLE = "STATION"
    KMH_PER_MS = 3.6

    @staticmethod
    def _get(path: str):
        """Follows AEMET's two-step answer: an envelope first, then the data at the URL it gives."""

        envelope_keys = AemetDataset.META["envelope"]

        # Ask for the envelope with the API key
        resp = HTTPUtils.get(f"{Environment.require(AemetDataset.URL_VARIABLE)}/{path}",
                             headers={AemetDataset.META["api_key_header"]: Environment.require(AemetDataset.KEY_VARIABLE)})
        resp.raise_for_status()
        envelope = resp.json()

        # Anything but an OK envelope with a data link is an error
        if envelope.get(envelope_keys["status"]) != envelope_keys["ok"] or envelope_keys["data"] not in envelope:
            raise AemetDataset.AemetError(f"AEMET request failed: {envelope.get(envelope_keys['description'], envelope)}")

        # Download the data itself, which AEMET serves in Latin-1
        data = HTTPUtils.get(envelope[envelope_keys["data"]])
        data.raise_for_status()
        return json.loads(data.content.decode(AemetDataset.META["encoding"]))

    @staticmethod
    def _number(value) -> float:
        """A numeric value; trace precipitation counts as 0 and an empty value as NaN."""

        if value in AemetDataset.META["trace_precipitation"]:
            return 0.0

        try:
            return float(value)
        except (TypeError, ValueError):
            return float("nan")

    @staticmethod
    def _local(day: pd.Timestamp, hour: int) -> pd.Timestamp:
        """Local time `hour` hours into `day`; NaT for hours a DST change skips or repeats."""
        return (day + pd.Timedelta(hours=hour)).tz_localize(AemetDataset.META["timezone"], ambiguous="NaT",
                                                            nonexistent="NaT")

    @staticmethod
    def hourly_forecast(municipality: str | None = None) -> pd.DataFrame:
        """Official hourly forecast for a municipality (INE code), about 48-72 h.

        Precipitation is the sum over the hour ENDING at the timestamp, to match the other
        connectors. Probabilities come in 6-hour blocks and are repeated on every hour of their block."""

        keys, local = AemetDataset.META["forecast"], AemetDataset._local
        number = AemetDataset._number
        municipality = municipality or Environment.require(AemetDataset.MUNICIPALITY_VARIABLE)
        endpoint = AemetDataset.META["endpoints"]["hourly_forecast"].format(municipality=municipality)
        days = AemetDataset._get(endpoint)[0][keys["prediction"]][keys["days"]]
        hourly: dict[str, dict[pd.Timestamp, float]] = {}
        blocks: dict[str, dict[pd.Timestamp, float]] = {}

        # For every forecast day
        for day in days:
            date = pd.Timestamp(day[keys["date"]])

            # Values valid AT the hour
            for field, name in keys["at_hour"].items():
                for item in day.get(field, []):
                    hourly.setdefault(name, {})[local(date, int(item[keys["period"]]))] = number(item[keys["value"]])

            # Sums over the hour that STARTS at the period: shift to the end of the hour
            for field, name in keys["hour_sums"].items():
                for item in day.get(field, []):
                    hourly.setdefault(name, {})[local(date, int(item[keys["period"]]) + 1)] = number(item[keys["value"]])

            # Wind items carry either a mean speed or a gust, in km/h
            for item in day.get(keys["wind"], []):
                when = local(date, int(item[keys["period"]]))
                if keys["wind_speed"] in item:
                    hourly.setdefault(keys["wind_speed_column"], {})[when] = number(item[keys["wind_speed"]][0]) / AemetDataset.KMH_PER_MS
                elif keys["value"] in item:
                    hourly.setdefault(keys["wind_gust_column"], {})[when] = number(item[keys["value"]]) / AemetDataset.KMH_PER_MS

            # Probabilities over blocks such as "0814": repeat them on every hour ending inside the block
            for field, name in keys["block_probabilities"].items():
                for item in day.get(field, []):
                    period = item[keys["period"]]
                    first, last = int(period[:2]), int(period[2:])
                    span = (last - first) % 24 or 24
                    for offset in range(1, span + 1):
                        blocks.setdefault(name, {})[local(date, first + offset)] = number(item[keys["value"]])

        # One row per UTC hour, dropping the hours a DST change made ambiguous
        df = pd.DataFrame({**hourly, **blocks})
        df = df[df.index.notna()]
        df.index = pd.DatetimeIndex(df.index).tz_convert("UTC").rename("time")
        return df.sort_index()

    @staticmethod
    def station_observations(station: str | None = None) -> pd.DataFrame:
        """Hourly observations from one AEMET station (IDEMA code) for roughly the last 12-24 hours.
        Call it on a schedule and append to build a history; columns depend on what the station measures."""

        keys = AemetDataset.META["observations"]
        station = station or Environment.require(AemetDataset.STATION_VARIABLE)
        endpoint = AemetDataset.META["endpoints"]["station_observations"].format(station=station)
        df = pd.DataFrame(AemetDataset._get(endpoint))

        # Keep the measurements this station has, under the tidy names
        present = {src: dst for src, dst in keys["fields"].items() if src in df.columns}
        out = df[list(present)].rename(columns=present).apply(pd.to_numeric, errors="coerce")

        out.index = pd.DatetimeIndex(pd.to_datetime(df[keys["time"]], utc=True), name="time")
        return out.sort_index()

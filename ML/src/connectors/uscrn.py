"""
uscrn.py
Connects to the USCRN station online data repository

Written by Diego Revilla on 12-04-2026
Copyright University of Deusto
"""

from __future__ import annotations

from http import HTTPStatus
from pathlib import Path

import pandas as pd

from core import Environment, Metadata

from .utils import HTTPUtils


class UscrnDataset:
    """Station-year files of one USCRN station, downloaded once and parsed into hourly frames."""

    URL_VARIABLE = "USCRN_URL"
    CACHE_DIR_VARIABLE = "USCRN_CACHE_DIR"

    def __init__(self, url: str | None = None, cache_dir: Path | None = None) -> None:
        self.url = (url or Environment.require(self.URL_VARIABLE)).rstrip("/")
        self.cache_dir = cache_dir or Environment.path(self.CACHE_DIR_VARIABLE)
        self.meta = Metadata.load(__file__, "uscrn")

    def _download(self, station: str, year: int) -> Path:
        """Downloads one station-year file, reusing a cached copy."""
        name = self.meta["file_name"].format(year=year, station=station)
        dest = self.cache_dir / name

        # if already downloaded, skip it
        if dest.exists():
            return dest

        resp = HTTPUtils.get(f"{self.url}/{year}/{name}")

        # if we couldn't find the file neither cached or online, raise it
        if resp.status_code == HTTPStatus.NOT_FOUND:
            raise FileNotFoundError(f"No USCRN file for station {station!r} in {year}")

        resp.raise_for_status()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(resp.content)

        return dest

    def read_file(self, path: Path | str) -> pd.DataFrame:
        """Reads the cached USCRN file into a dataframe"""

        raw = pd.read_csv(path, sep=r"\s+", header=None, names=self.meta["raw_columns"],
                          dtype={c: str for c in self.meta["text_columns"]})
        index = pd.to_datetime(raw[self.meta["date_column"]] + raw[self.meta["time_column"]],
                               format=self.meta["timestamp_format"], utc=True)
        out = pd.DataFrame(index=pd.DatetimeIndex(index, name="time"))

        # populate the dataframe with the measurements, blanking missing codes and flagged values
        for measurement in self.meta["measurements"]:
            column = raw[measurement["raw"]]
            values = column.astype(float).where(column > self.meta["missing_above"])

            # only some measurements have a QC flag column
            if measurement["flag"] is not None:
                values = values.where(raw[measurement["flag"]] == 0)

            out[measurement["tidy"]] = values.to_numpy()

        out.attrs = {
            "latitude": float(raw[self.meta["latitude_column"]].iloc[-1]),
            "longitude": float(raw[self.meta["longitude_column"]].iloc[-1]),
        }
        return out

    def load(self, station: str, years: list[int]) -> pd.DataFrame:
        """Returns the dataframe for a station. Uses caches if possible."""

        frames = [self.read_file(self._download(station, y)) for y in sorted(years)]
        df = pd.concat(frames).sort_index()
        df = df[~df.index.duplicated(keep="last")]
        df = df.loc[:df.dropna(how="all").index.max()].asfreq("h")
        df.attrs = {**frames[-1].attrs, "station": station}

        return df

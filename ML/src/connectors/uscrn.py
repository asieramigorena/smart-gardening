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

from core import Environment

from .utils import HTTPUtils
from ..core import Metadata

class UscrnDataset:
    """Station-year files of one USCRN station, downloaded once and parsed into hourly frames."""

    CACHE_DIR_VARIABLE = "USCRN_CACHE_DIR"

    def __init__(self, url: str | None = None) -> None:
        self.url = url or Environment.require("USCRN_URL")
        self.df = None
        self.meta = Metadata.load(__file__, "uscrn")

    def _download(self, station: str, year: int, dest_dir: Path | str, *, refresh: bool | None = None) -> Path:
        """Downloads one station-year file, reusing a cached copy unless the current year is stale."""

        dest = Environment.require("USCRN_CACHE_DIR") / Path(dest_dir) / f"{station}_{year}.txt"

        # If already downloaded, skip it
        if dest.exists():
            return dest

        resp = HTTPUtils.get(self.url)

        #if we couldnt find the file neither cached or online, raise it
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

        # populate the dataframe with the measurements.
        for measurement in self.meta["measurements"]:
            column = raw[measurement["raw"]]
            values = column.astype(float).where(column > self.meta["missing_above"])
            if measurement["flag"] is not None:
                values = values.where(raw[measurement["flag"]] == 0)
            out[measurement["tidy"]] = values.to_numpy()

        out.attrs = {
            "latitude": float(raw[self.meta["latitude_column"]].iloc[-1]),
            "longitude": float(raw[self.meta["longitude_column"]].iloc[-1]),
        }
        return out

    def load(self,station: str, years: list[int]) -> pd.DataFrame:
        """Returns the dataframe for a station. Uses caches if possible."""

        frames = [UscrnDataset.read_file(UscrnDataset.download(station, y, self.CACHE_DIR_VARIABLE)) for y in sorted(years)]
        df = pd.concat(frames).sort_index()
        df = df[~df.index.duplicated(keep="last")]
        df = df.loc[:df.dropna(how="all").index.max()].asfreq("h")
        df.attrs = {**frames[-1].attrs, "station": station}

        return df

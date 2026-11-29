"""
uscrn.py
Connects to the USCRN station online data repository

Written by Diego Revilla on 12-04-2026
Copyright University of Deusto
"""

from __future__ import annotations

import time
from http import HTTPStatus
from pathlib import Path

import pandas as pd
import tomllib

from core import Environment, Metadata

from .utils import HTTPUtils


class UscrnDataset:
    """Station-year files of one USCRN station, downloaded once and parsed into tidy hourly frames."""

    META = Metadata.load(__file__, "uscrn")
    URL_VARIABLE = "USCRN_URL"
    REFRESH_AFTER_S = 12 * 3600     # the current year's file grows every hour

    @staticmethod
    def filename(station: str, year: int) -> str:
        """Name of one station-year file on the NOAA server."""
        return UscrnDataset.META["file_name"].format(year=year, station=station)

    @staticmethod
    def download(station: str, year: int, dest_dir: Path | str, *, refresh: bool | None = None) -> Path:
        """Downloads one station-year file, reusing a cached copy unless the current year is stale."""

        dest = Path(dest_dir) / UscrnDataset.filename(station, year)

        # Reuse the cached file, except the current year once it is older than the refresh period
        if dest.exists():
            if refresh is None:
                is_current_year = year == pd.Timestamp.now(tz="UTC").year
                refresh = is_current_year and (time.time() - dest.stat().st_mtime) > UscrnDataset.REFRESH_AFTER_S
            if not refresh:
                return dest

        # Fetch the file; a missing year is a 404, not a transient error
        url = tomllib.loads("config/config.toml".read_text(encoding="utf-8"))["links"]["USCRN_link"] + UscrnDataset.filename(station, year)
        resp = HTTPUtils.get(url)
        if resp.status_code == HTTPStatus.NOT_FOUND:
            raise FileNotFoundError(f"No USCRN file for station {station!r} in {year}")
        resp.raise_for_status()

        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(resp.content)
        return dest

    @staticmethod
    def read_file(path: Path | str) -> pd.DataFrame:
        """Parses one station-year file into a tidy hourly frame (UTC, end of hour).
        Missing codes (-9999, -99) and values with a non-zero QC flag become NaN."""

        meta = UscrnDataset.META

        # Fixed-width columns separated by spaces; identifiers stay text
        raw = pd.read_csv(path, sep=r"\s+", header=None, names=meta["raw_columns"],
                          dtype={c: str for c in meta["text_columns"]})
        index = pd.to_datetime(raw[meta["date_column"]] + raw[meta["time_column"]],
                               format=meta["timestamp_format"], utc=True)
        out = pd.DataFrame(index=pd.DatetimeIndex(index, name="time"))

        # Rename each measurement, blanking missing codes and flagged values
        for measurement in meta["measurements"]:
            column = raw[measurement["raw"]]
            values = column.astype(float).where(column > meta["missing_above"])
            if measurement["flag"] is not None:
                values = values.where(raw[measurement["flag"]] == 0)
            out[measurement["tidy"]] = values.to_numpy()

        # The station's position, from its latest record
        out.attrs = {
            "latitude": float(raw[meta["latitude_column"]].iloc[-1]),
            "longitude": float(raw[meta["longitude_column"]].iloc[-1]),
        }
        return out

    @staticmethod
    def load(station: str, years: list[int], cache_dir: Path | str) -> pd.DataFrame:
        """Downloads (if needed) and joins several years of one station on a gap-free hourly index.

        Missing hours show up as NaN rows; latitude and longitude are in ``df.attrs``. Soil moisture
        probes read falsely low in frozen soil: mask rows with soil temperature ≤ 0.5 °C before training."""

        # Parse every year and keep the latest copy of any repeated hour
        frames = [UscrnDataset.read_file(UscrnDataset.download(station, y, cache_dir)) for y in sorted(years)]
        df = pd.concat(frames).sort_index()
        df = df[~df.index.duplicated(keep="last")]

        # Regular hourly index up to the last hour with any observation
        last_observed = df.dropna(how="all").index.max()
        df = df.loc[:last_observed].asfreq("h")

        df.attrs = {**frames[-1].attrs, "station": station}
        return df

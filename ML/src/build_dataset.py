"""
build_dataset.py
Assembles the hourly table for one USCRN station.

    python ML/src/build_dataset.py                       # Darrington, 2026 to now
    python ML/src/build_dataset.py --years 2025 2026

Joins, on the UTC hour:
  - station measurements (soil moisture and temperature by depth, rain,
    radiation, air temperature, humidity)               no prefix
  - Open-Meteo observed weather for what the station lacks (wind, pressure,
    ET0)                                                 prefix om_
  - Open-Meteo forecasts as issued 1, 2 and 3 days ahead  prefix fc_

Written by Diego Revilla on 12-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd

from connectors import OpenMeteoDataset, UscrnDataset
from core import Paths


class StationTableBuilder:
    """Joins one station's record with the Open-Meteo reanalysis and archived forecasts."""

    DEFAULT_STATION = "WA_Darrington_21_NNE"
    FIRST_FORECAST_YEAR = 2026      # Open-Meteo's archive of past forecast runs starts here
    OBSERVED_PREFIX = "om_"
    FORECAST_PREFIX = "fc_"
    OUTPUT_SUFFIX = "_hourly.parquet"

    def __init__(self, station: str, years: list[int], data_dir: Path):
        self.station, self.years, self.data_dir = station, years, data_dir

    @property
    def output(self) -> Path:
        return self.data_dir / Paths.PROCESSED.name / f"{self.station}{self.OUTPUT_SUFFIX}"

    def build(self) -> pd.DataFrame:
        """The joined hourly table, with the station's position in attrs."""

        # The station record sets the period and the position
        station_df = UscrnDataset.load(self.station, self.years, self.data_dir / Paths.RAW.name / Paths.RAW_USCRN.name)
        lat, lon = station_df.attrs["latitude"], station_df.attrs["longitude"]
        start, end = station_df.index.min().date(), station_df.index.max().date()

        # Reanalysis for the variables the station lacks
        observed = OpenMeteoDataset.observed(lat, lon, start, end).add_prefix(self.OBSERVED_PREFIX)
        table = station_df.join(observed, how="left")

        # Archived forecasts, where the archive reaches
        forecast_start = max(pd.Timestamp(start), pd.Timestamp(self.FIRST_FORECAST_YEAR, 1, 1)).date()
        if forecast_start <= end:
            issued = OpenMeteoDataset.forecast_as_issued(lat, lon, forecast_start, end).add_prefix(self.FORECAST_PREFIX)
            table = table.join(issued, how="left")

        table.attrs = station_df.attrs
        return table

    @classmethod
    def main(cls) -> None:
        """Command line: build, write and report coverage."""

        this_year = pd.Timestamp.now(tz="UTC").year
        parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
        parser.add_argument("--station", default=cls.DEFAULT_STATION)
        parser.add_argument("--years", type=int, nargs="+", default=list(range(cls.FIRST_FORECAST_YEAR, this_year + 1)))
        parser.add_argument("--data-dir", type=Path, default=Paths.DATA)
        args = parser.parse_args()

        # Build and write the table
        builder = cls(args.station, args.years, args.data_dir)
        table = builder.build()
        builder.output.parent.mkdir(parents=True, exist_ok=True)
        table.to_parquet(builder.output)

        # Report what share of hours each column covers
        print(f"{builder.output}: {len(table):,} hourly rows, {table.index.min()} to {table.index.max()}")
        coverage = (table.notna().mean() * 100).round(1)
        print("Coverage (% of hours with a value):")
        print(coverage.to_string())


if __name__ == "__main__":
    StationTableBuilder.main()

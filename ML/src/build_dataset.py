"""
build_dataset.py
Assembles the hourly table for one USCRN station.

    python ML/src/build_dataset.py                       # Darrington, 2026 to now
    python ML/src/build_dataset.py --years 2025 2026

Joins, on the UTC hour, the station measurements (no prefix), the Open-Meteo reanalysis for
what the station lacks (prefix om_) and Open-Meteo forecasts as issued 1-3 days ahead (prefix fc_).

Written by Diego Revilla on 12-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

import argparse

import pandas as pd

from connectors import OpenMeteoDataset, UscrnDataset
from core import Paths


class StationTableBuilder:
    """Joins one station's record with the Open-Meteo reanalysis and archived forecasts."""

    DEFAULT_STATION = "WA_Darrington_21_NNE"
    FIRST_FORECAST_YEAR = 2026      # Open-Meteo's archive of past forecast runs starts here
    OUTPUT_SUFFIX = "_hourly.parquet"

    def __init__(self, station: str, years: list[int]):
        self.station, self.years = station, years
        self.output = Paths.PROCESSED / f"{station}{self.OUTPUT_SUFFIX}"

    def build(self) -> pd.DataFrame:
        """The joined hourly table, with the station's position in attrs."""
        weather = OpenMeteoDataset()
        station_df = UscrnDataset().load(self.station, self.years)
        lat, lon = station_df.attrs["latitude"], station_df.attrs["longitude"]
        start, end = station_df.index.min().date(), station_df.index.max().date()
        table = station_df.join(weather.observed(lat, lon, start, end).add_prefix(weather.observed_prefix), how="left")
        forecast_start = max(pd.Timestamp(start), pd.Timestamp(self.FIRST_FORECAST_YEAR, 1, 1)).date()

        # archived forecasts only exist from FIRST_FORECAST_YEAR on
        if forecast_start <= end:
            issued = weather.forecast_as_issued(lat, lon, forecast_start, end).add_prefix(weather.forecast_prefix)
            table = table.join(issued, how="left")

        table.attrs = station_df.attrs
        return table

    def write(self) -> pd.DataFrame:
        """Builds the table and stores it under data/processed/."""
        table = self.build()
        self.output.parent.mkdir(parents=True, exist_ok=True)
        table.to_parquet(self.output)

        return table


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--station", default=StationTableBuilder.DEFAULT_STATION)
    parser.add_argument("--years", type=int, nargs="+",
                        default=list(range(StationTableBuilder.FIRST_FORECAST_YEAR, pd.Timestamp.now(tz="UTC").year + 1)))
    args = parser.parse_args()

    builder = StationTableBuilder(args.station, args.years)
    table = builder.write()
    print(f"{builder.output}: {len(table):,} hourly rows, {table.index.min()} to {table.index.max()}")
    print("Coverage (% of hours with a value):")
    print((table.notna().mean() * 100).round(1).to_string())


if __name__ == "__main__":
    main()

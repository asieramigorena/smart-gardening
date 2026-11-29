"""
fetch_site_weather.py
Caches Open-Meteo observed weather and as-issued forecasts for a dashboard site.

    python ML/dashboard/fetch_site_weather.py bilbao                 # coordinates from metadata/site_weather.json
    python ML/dashboard/fetch_site_weather.py mysite 43.26 -2.93     # any other point

Writes data/raw/open_meteo/<name>_observed.parquet and <name>_issued.parquet, once: an existing
file is never downloaded again (delete it to fetch it anew). Only what the Controller tab reads:
observed rain and ET₀, ERA5-Land soil moisture (the site's stand-in probes) and forecast rain,
rain probability and ET₀ as issued.

Written by Diego Revilla on 28-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from connectors import OpenMeteoDataset  # noqa: E402
from core import Metadata, Paths  # noqa: E402

META = Metadata.load(__file__, "site_weather")


class SiteWeather:
    """The two cached Open-Meteo files of one site."""

    OBSERVED, ISSUED = "observed", "issued"

    def __init__(self, name: str, lat: float, lon: float):
        self.name, self.lat, self.lon = name, lat, lon
        self.weather = OpenMeteoDataset()

    def path(self, kind: str) -> Path:
        return Paths.RAW_OPEN_METEO / f"{self.name}_{kind}.parquet"

    def fetch(self, kind: str) -> pd.DataFrame:
        end = pd.Timestamp.now(tz="UTC").date().isoformat()

        if kind == self.OBSERVED:
            return self.weather.observed(self.lat, self.lon, META["start"], end, META["observed_variables"])

        return self.weather.forecast_as_issued(self.lat, self.lon, META["start"], end, META["forecast_variables"])

    def cache(self) -> None:
        Paths.RAW_OPEN_METEO.mkdir(parents=True, exist_ok=True)

        # each file is downloaded once
        for kind in (self.OBSERVED, self.ISSUED):
            if self.path(kind).exists():
                print(self.name, kind, "cached", flush=True)
                continue

            frame = self.fetch(kind)
            frame.to_parquet(self.path(kind))
            print(self.name, kind, frame.shape, flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("name")
    parser.add_argument("lat", type=float, nargs="?")
    parser.add_argument("lon", type=float, nargs="?")
    args = parser.parse_args()
    known = META["sites"].get(args.name, {})

    # a site without coordinates must be one the metadata knows
    if args.lat is None and not known:
        parser.error(f"give lat and lon for {args.name!r}; known sites: {', '.join(META['sites'])}")

    SiteWeather(args.name, args.lat if args.lat is not None else known["lat"],
                args.lon if args.lon is not None else known["lon"]).cache()


if __name__ == "__main__":
    main()

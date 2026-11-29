"""
build_dashboard_data.py
Prepares the data files for the local dashboard (ML/dashboard).

    python ML/dashboard/fetch_site_weather.py bilbao          # once, cached
    python ML/src/build_dataset.py
    python ML/dashboard/build_dashboard_data.py

Writes into data/dashboard/app/:
  meta.json              build time and the site shown in the header
  series_bilbao.json     hourly record: rain, ET₀, ERA5-Land soil moisture and forecasts as issued
  series_darrington.json hourly record: the Darrington table the forest is trained on

Only what the forest or the controller reads is included.

Written by Diego Revilla on 28-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from connectors import OpenMeteoDataset  # noqa: E402
from core import Metadata, Paths  # noqa: E402

SERIES = Metadata.load(__file__, "series")
WEATHER = Metadata.load(__file__, "site_weather")


class DashboardData:
    """The files the web app reads."""

    OUT = Paths.DASHBOARD
    META_FILE = "meta.json"
    SERIES_FILE = "series_{site}.json"
    LEAD_SEPARATOR = "_lead"
    COMPACT = (",", ":")

    def __init__(self):
        self.now = pd.Timestamp.now(tz="UTC").floor("h")
        self.OUT.mkdir(parents=True, exist_ok=True)

    def series_json(self, frame: pd.DataFrame, site: str) -> None:
        path = self.OUT / self.SERIES_FILE.format(site=site)
        frame = frame.asfreq("h")
        cols = {name: [None if np.isnan(v) else v for v in frame[name].astype(float).round(SERIES["decimals"]).to_numpy()]
                for name in frame.columns}
        path.write_text(json.dumps({"t0": int(frame.index[0].timestamp()), "dt": 3600, "n": len(frame), "cols": cols},
                                   separators=self.COMPACT))
        print(f"{path.name}: {len(frame):,} hours x {len(cols)} columns, {path.stat().st_size / 1e6:.1f} MB")

    def bilbao_series(self) -> pd.DataFrame:
        files = SERIES["bilbao"]
        observed = pd.read_parquet(Paths.RAW_OPEN_METEO / files["observed"])[WEATHER["observed_variables"]]
        issued = pd.read_parquet(Paths.RAW_OPEN_METEO / files["issued"])
        forecasts = [c for c in issued.columns if c.rsplit(self.LEAD_SEPARATOR, 1)[0] in WEATHER["forecast_variables"]]
        observed = observed.dropna(how="all").loc[:self.now]

        return observed.join(issued[forecasts].add_prefix(OpenMeteoDataset().forecast_prefix), how="left")

    @staticmethod
    def darrington_series() -> pd.DataFrame:
        return pd.read_parquet(Paths.PROCESSED / SERIES["darrington"]["table"])

    def build(self) -> None:
        self.series_json(self.bilbao_series(), "bilbao")
        self.series_json(self.darrington_series(), "darrington")
        (self.OUT / self.META_FILE).write_text(json.dumps({"built_at": int(self.now.timestamp()), "site": SERIES["site"]},
                                                          separators=self.COMPACT))
        print(f"{self.META_FILE} written")


if __name__ == "__main__":
    DashboardData().build()

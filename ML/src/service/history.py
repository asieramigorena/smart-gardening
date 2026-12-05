"""
history.py
What a request's window says about the node: hourly θ after the training pipeline's quality control,
the newest good reading, the air temperature and the valve openings.

Written by Diego Revilla on 04-12-2026
Copyright University of Deusto
"""

from __future__ import annotations

import math

import pandas as pd

from core import Metadata
from garden import Zone
from training import ProbeFlag, SensorQualityControl

from .devices import ProbeCalibration


class NodeHistory:
    """The node's recent past, from the readings and openings of one request."""

    def __init__(self, request: dict, zone: Zone, calibration: ProbeCalibration) -> None:
        self.meta = Metadata.load(__file__, "service")
        self.zone = zone
        self.probe = next(iter(zone.probes))
        self.decide_at = pd.Timestamp(request["decide_at"])
        readings = pd.DataFrame(request["readings"])
        readings.index = pd.DatetimeIndex(pd.to_datetime(readings.pop("ts"), utc=True))
        readings = readings.sort_index()
        self.readings = readings
        self.first_reading = readings.index[0]
        self.openings = sorted((pd.Timestamp(o["started_at"]), o["duration_s"]) for o in request["valve_openings"])
        theta = pd.Series(calibration.theta(readings["soil_moisture_raw"].to_numpy(dtype=float), zone.soil.theta_sat),
                          index=readings.index)
        hours = pd.date_range(self.decide_at.ceil("h") - pd.Timedelta(hours=self.meta["window_h"]),
                              self.decide_at.ceil("h"), freq="h")
        self.hourly = theta.resample("h", label="right", closed="right").mean().reindex(hours)
        frame = pd.DataFrame({self.probe.channel: self.hourly}, index=hours)
        frame.index.freq = "h"
        clean, masks = SensorQualityControl(zone).apply(frame)
        self.flags = masks.iloc[:, 0]
        self.good = clean[self.probe.channel].dropna()

    @property
    def window_h(self) -> float:
        return (self.decide_at - self.first_reading) / pd.Timedelta(hours=1)

    @property
    def newest_age_h(self) -> float:
        return (self.decide_at - self.readings.index[-1]) / pd.Timedelta(hours=1)

    @property
    def last_good(self) -> tuple[pd.Timestamp, float] | None:
        """end of the newest hour with a θ that passed the checks, and that θ"""
        return (self.good.index[-1], float(self.good.iloc[-1])) if len(self.good) else None

    @property
    def hours_since_good_reading(self) -> float:
        """hours since the newest good reading; the whole window when there is none"""

        if self.last_good is None:
            return float(self.meta["window_h"])

        good_hour = self.last_good[0]
        inside = self.readings.index[(self.readings.index > good_hour - pd.Timedelta(hours=1)) & (self.readings.index <= good_hour)]

        return max((self.decide_at - inside[-1]) / pd.Timedelta(hours=1), 0.0)

    @property
    def theta_now(self) -> float | None:
        """the newest good θ, unless it is older than stale_after_h"""

        if self.last_good is None or self.hours_since_good_reading > self.meta["stale_after_h"]:
            return None

        return self.last_good[1]

    @property
    def probe_flag(self) -> int:
        """flags of the newest hour with a value; missing when the probe has given none for stale_after_h"""
        has_reading = self.hourly.notna()

        if not has_reading.any() or self.hours_since_good_reading > self.meta["stale_after_h"]:
            return int(ProbeFlag.MISSING)

        return int(self.flags[has_reading].iloc[-1])

    @property
    def flag_names(self) -> list[str]:
        return [f.name.lower() for f in ProbeFlag if f and self.probe_flag & int(f)]

    @property
    def theta_change_1h(self) -> float | None:
        """θ of the newest good hour minus the hour before, when both passed the checks"""

        if self.last_good is None:
            return None

        before = self.good.get(self.last_good[0] - pd.Timedelta(hours=1))

        return None if before is None else self.last_good[1] - float(before)

    @property
    def air_temp_c(self) -> float | None:
        """the newest air temperature within air_temp_max_age_h"""

        if "air_temp" not in self.readings:
            return None

        recent = self.readings["air_temp"].dropna()
        recent = recent[recent.index >= self.decide_at - pd.Timedelta(hours=self.meta["air_temp_max_age_h"])]

        return float(recent.iloc[-1]) if len(recent) else None

    @property
    def hours_since_irrigation(self) -> float:
        """hours since the newest opening started; infinite without one"""

        if not self.openings:
            return math.inf

        return max((self.decide_at - self.openings[-1][0]) / pd.Timedelta(hours=1), 0.0)

    def irrigation_mm_since(self, start: pd.Timestamp) -> float:
        """net water the valve put into the root zone after start (mm)"""
        system = self.zone.irrigation
        seconds = sum(duration for started, duration in self.openings if started > start)

        return seconds * system.flow_l_h * system.application_efficiency / 3600.0 / self.zone.area_m2

    def ignored_inputs(self, ignorable: list[str]) -> list[str]:
        """request fields present in the readings that the model does not use"""
        return [name for name in ignorable if name in self.readings and self.readings[name].notna().any()]

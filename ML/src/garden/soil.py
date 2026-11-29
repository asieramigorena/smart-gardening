"""
soil.py
Soil water-holding limits (FAO-56 ch. 8).

    θ_sat  saturation (total porosity)
    θ_FC   field capacity, what the soil holds after free drainage (~2 days)
    θ_WP   permanent wilting point, below which roots cannot extract water
    TAW    total available water = 1000 (θ_FC − θ_WP) Z_r          [mm]
    RAW    readily available water = p · TAW                        [mm]
    θ_refill = θ_FC − p (θ_FC − θ_WP), the moisture at which stress starts

Written by Diego Revilla on 12-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace

import numpy as np
import pandas as pd

from .errors import DataError, ValidationError


@dataclass(frozen=True, slots=True, kw_only=True)
class Soil:
    """Hydraulic description of one soil: volumetric moisture (m³/m³) and rates in mm/h."""

    key: str
    name: str
    theta_sat: float
    theta_fc: float
    theta_wp: float
    ksat_mm_h: float
    intake_rate_mm_h: float
    source: str = ""

    CALIBRATED_SUFFIX = "@calibrated"
    SATURATION_MARGIN = 0.01

    def __post_init__(self) -> None:

        # the limits must be ordered
        if not 0.0 < self.theta_wp < self.theta_fc < self.theta_sat < 1.0:
            raise ValidationError(f"Soil {self.key!r}", f"need 0 < θ_WP < θ_FC < θ_sat < 1, "
                                                        f"got {self.theta_wp}, {self.theta_fc}, {self.theta_sat}")

        # rates divide other quantities
        if self.ksat_mm_h <= 0 or self.intake_rate_mm_h <= 0:
            raise ValidationError(f"Soil {self.key!r}", "conductivity and intake rate must be positive")

    @property
    def available_water(self) -> float:
        """θ_FC − θ_WP (m³/m³)"""
        return self.theta_fc - self.theta_wp

    def taw_mm(self, root_depth_m):
        """total available water in the root zone (mm)"""
        return 1000.0 * self.available_water * np.asarray(root_depth_m, dtype=float)

    def raw_mm(self, root_depth_m, depletion_fraction):
        """readily available water (mm): what can be used before stress"""
        return np.asarray(depletion_fraction, dtype=float) * self.taw_mm(root_depth_m)

    def theta_refill(self, depletion_fraction):
        """moisture at which the plant starts to suffer (m³/m³)"""
        return self.theta_fc - np.asarray(depletion_fraction, dtype=float) * self.available_water

    def relative_depletion(self, theta):
        """D_r / TAW: 0 at field capacity, 1 at the wilting point"""
        return (self.theta_fc - np.asarray(theta, dtype=float)) / self.available_water

    def calibrated(self, calibration: SoilCalibration) -> Soil:
        """a copy whose limits come from the probe record"""
        return replace(self, key=f"{self.key}{self.CALIBRATED_SUFFIX}", theta_fc=calibration.theta_fc,
                       theta_wp=calibration.theta_wp,
                       theta_sat=max(self.theta_sat, calibration.theta_max + self.SATURATION_MARGIN),
                       source=f"{self.source}; θ_FC and θ_WP calibrated from probes ({calibration.method})")

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class SoilCalibration:
    """θ_FC as the median moisture 48 h after a soaking rain; θ_WP lowered to the record's floor if needed."""

    theta_fc: float
    theta_wp: float
    theta_max: float
    events: int
    method: str = "post-drainage median"

    @classmethod
    def from_record(cls, theta: pd.Series, rain_mm: pd.Series, texture: Soil, *, soak_mm: float = 10.0,
                    drainage_h: int = 48, dry_tolerance_mm: float = 0.5, wp_quantile: float = 0.005,
                    min_events: int = 3) -> SoilCalibration:
        theta = theta.astype(float)
        rain = rain_mm.reindex(theta.index).fillna(0.0)
        rain_24h = rain.rolling(24, min_periods=1).sum()
        rain_after = rain[::-1].rolling(drainage_h, min_periods=1).sum()[::-1].shift(-1)
        soaked = (rain_24h >= soak_mm) & (rain_after <= dry_tolerance_mm)
        samples = theta.shift(-drainage_h)[soaked & ~soaked.shift(1, fill_value=False)].dropna()

        # too few drainage events give a noisy median
        if len(samples) < min_events:
            raise DataError(f"only {len(samples)} drainage events found; need {min_events} to estimate θ_FC")

        theta_fc = float(samples.median())
        theta_wp = min(texture.theta_wp, float(theta.quantile(wp_quantile)))

        # the floor must stay below field capacity
        if theta_wp >= theta_fc:
            raise DataError(f"calibrated θ_WP {theta_wp:.3f} is not below θ_FC {theta_fc:.3f}")

        return cls(theta_fc=round(theta_fc, 4), theta_wp=round(theta_wp, 4),
                   theta_max=float(theta.max()), events=len(samples))

    def to_dict(self) -> dict:
        return asdict(self)

"""
devices.py
The field nodes' soil-moisture probes (ML/config/devices.toml): which zone each one is in and how its
raw ADC count becomes volumetric θ.

Written by Diego Revilla on 04-12-2026
Copyright University of Deusto
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from core import Paths
from garden import ConfigError, ValidationError


@dataclass(frozen=True, slots=True, kw_only=True)
class ProbeCalibration:
    """Two-point linear map from the raw count to θ (m³/m³)."""

    device_id: str
    zone: str
    raw_dry: float
    raw_wet: float
    theta_dry: float
    theta_wet: float
    provisional: bool = False

    def __post_init__(self) -> None:

        # two distinct points, wetter soil holding more water
        if self.raw_dry == self.raw_wet or not 0.0 <= self.theta_dry < self.theta_wet <= 1.0:
            raise ValidationError(f"Device {self.device_id!r}", "need raw_dry ≠ raw_wet and 0 ≤ theta_dry < theta_wet ≤ 1")

    def theta(self, raw, theta_max: float) -> np.ndarray:
        """θ for raw counts, clipped to [0, theta_max]; NaN where the count is missing"""
        raw = np.asarray(raw, dtype=float)
        slope = (self.theta_wet - self.theta_dry) / (self.raw_wet - self.raw_dry)

        return np.clip(self.theta_dry + (raw - self.raw_dry) * slope, 0.0, theta_max)


class Devices:
    """Every calibrated device, by device_id."""

    SCHEMA_VERSION = 1
    TABLE = "devices"

    def __init__(self, path: Path = Paths.DEVICES_CONFIG) -> None:
        doc = tomllib.loads(path.read_text())

        # only the current file format is understood
        if doc.get("schema_version") != self.SCHEMA_VERSION:
            raise ConfigError(str(path), f"schema_version must be {self.SCHEMA_VERSION}")

        self.calibrations = {key: ProbeCalibration(device_id=key, **spec) for key, spec in doc.get(self.TABLE, {}).items()}

    def get(self, device_id: str) -> ProbeCalibration | None:
        return self.calibrations.get(device_id)

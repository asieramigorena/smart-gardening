"""
quality.py
Moisture-probe quality control (ML/docs/README.md §9): a bit mask of problems per reading.

Written by Diego Revilla on 12-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntFlag

import numpy as np
import pandas as pd

from garden import SoilProbe, Zone

from .columns import Columns


class ProbeFlag(IntFlag):
    """Problems found in one reading; frozen soil makes dielectric probes read falsely dry."""

    OK = 0
    MISSING = 1
    OUT_OF_RANGE = 2
    STUCK = 4
    SPIKE = 8
    FROZEN_SOIL = 16


@dataclass(frozen=True, slots=True, kw_only=True)
class QualitySettings:
    theta_min: float = 0.0
    theta_max: float = 0.6
    stuck_hours: int = 72
    spike_threshold: float = 0.05
    freezing_c: float = 0.5


class SensorQualityControl:
    """Applies the checks to every probe of a zone."""

    def __init__(self, zone: Zone, settings: QualitySettings = QualitySettings()):
        self.zone, self.settings = zone, settings

    def flags(self, frame: pd.DataFrame, probe: SoilProbe) -> pd.Series:
        s = self.settings
        theta = frame[probe.channel].astype(float)
        run_length = theta.groupby((theta.diff() != 0).cumsum()).transform("size")
        rise, fall = theta - theta.shift(1), theta - theta.shift(-1)
        checks = {
            ProbeFlag.MISSING: theta.isna(),
            ProbeFlag.OUT_OF_RANGE: (theta < s.theta_min) | (theta > s.theta_max),
            ProbeFlag.STUCK: (run_length >= s.stuck_hours) & theta.notna(),
            ProbeFlag.SPIKE: (np.sign(rise) == np.sign(fall)) & (np.minimum(rise.abs(), fall.abs()) > s.spike_threshold),
        }
        flags = np.zeros(len(theta), dtype=np.int16)

        # frozen soil needs a temperature channel
        if probe.temperature_channel and probe.temperature_channel in frame:
            checks[ProbeFlag.FROZEN_SOIL] = frame[probe.temperature_channel] <= s.freezing_c

        # every failed check sets its bit
        for flag, hit in checks.items():
            flags |= np.where(hit.to_numpy(dtype=bool), int(flag), 0).astype(np.int16)

        return pd.Series(flags, index=theta.index, name=Columns.qc(probe.label))

    def apply(self, frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
        """clean readings (flagged values as NaN) and the flag masks"""
        clean, masks = {}, {}

        # every probe on its own
        for probe in self.zone.probes:
            flags = self.flags(frame, probe)
            clean[probe.channel] = frame[probe.channel].where(flags.to_numpy() == int(ProbeFlag.OK))
            masks[flags.name] = flags

        return pd.DataFrame(clean, index=frame.index), pd.DataFrame(masks, index=frame.index)

    @staticmethod
    def summary(masks: pd.DataFrame) -> dict[str, dict[str, int]]:
        """hours carrying each flag, per probe"""
        return {col: {flag.name.lower(): int(((masks[col].to_numpy() & int(flag)) > 0).sum()) for flag in ProbeFlag if flag}
                for col in masks}

"""
plant.py
Crop water-use parameters (FAO-56 single crop coefficient method) and the
planting that places a crop in time.

    ETc = Kc · ET₀                          crop water use (mm)
    Kc  follows the four-stage curve: flat at Kc_ini, linear rise during
        development, flat at Kc_mid, linear fall to Kc_end (FAO-56 fig. 25)
    Z_r grows linearly from Z_r,min at sowing to Z_r,max at the start of the
        mid-season stage (FAO-56 eq. 8-1 simplified)
    p   = p_table + 0.04 (5 − ETc[mm/day]), clipped to [0.1, 0.8]  (FAO-56 §8)

Written by Diego Revilla on 12-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
from enum import StrEnum

import numpy as np
import pandas as pd

from .errors import ValidationError


class GrowthStage(StrEnum):
    INITIAL = "initial"
    DEVELOPMENT = "development"
    MID = "mid"
    LATE = "late"
    FINISHED = "finished"  # after harvest (annuals) or end of season (perennials)


@dataclass(frozen=True, slots=True)
class StageLengths:
    """Length of each FAO-56 growth stage, in days."""

    initial: int
    development: int
    mid: int
    late: int

    def __post_init__(self) -> None:

        # a stage can be skipped, but the season cannot be empty
        if min(self.initial, self.development, self.mid, self.late) < 0 or self.total == 0:
            raise ValidationError("StageLengths", f"stage lengths must be non-negative and not all zero: {self}")

    @property
    def total(self) -> int:
        return self.initial + self.development + self.mid + self.late

    @property
    def boundaries(self) -> tuple[int, int, int, int]:
        """Day on which development, mid, late and the end begin."""
        development = self.initial
        mid = development + self.development
        late = mid + self.mid
        return development, mid, late, late + self.late


@dataclass(frozen=True, slots=True)
class CropCoefficients:
    initial: float
    mid: float
    end: float

    MAX = 1.5

    def __post_init__(self) -> None:

        # FAO-56 Kc values never exceed about 1.2; anything above MAX is a typo
        if not all(0.0 < k <= self.MAX for k in (self.initial, self.mid, self.end)):
            raise ValidationError("CropCoefficients", f"Kc values must be in (0, {self.MAX}]: {self}")


@dataclass(frozen=True, slots=True, kw_only=True)
class Plant:
    """One crop's water-use profile (FAO-56 tables 11, 12 and 22 unless ``source`` says otherwise).
    Adjust Kc_mid and Kc_end for climate (FAO-56 eq. 62) if humidity or wind differ much from
    RH_min 45 %, u₂ 2 m/s. Every method takes a day (or an array of days) since sowing / season start."""

    key: str
    name: str
    kc: CropCoefficients
    stages: StageLengths
    root_depth_min_m: float
    root_depth_max_m: float
    depletion_fraction: float
    perennial: bool = False
    source: str = ""

    MAX_ROOT_DEPTH_M = 3.0
    DEPLETION_LIMITS = (0.05, 0.8)
    ADJUSTED_DEPLETION_LIMITS = (0.1, 0.8)
    REFERENCE_ETC_MM_DAY = 5.0
    DEPLETION_PER_MM = 0.04

    def __post_init__(self) -> None:

        # roots grow from the minimum to the maximum depth
        if not 0.0 < self.root_depth_min_m <= self.root_depth_max_m <= self.MAX_ROOT_DEPTH_M:
            raise ValidationError(f"Plant {self.key!r}", f"need 0 < Z_r,min ≤ Z_r,max ≤ {self.MAX_ROOT_DEPTH_M} m")

        # FAO-56 table 22 range
        if not self.DEPLETION_LIMITS[0] <= self.depletion_fraction <= self.DEPLETION_LIMITS[1]:
            raise ValidationError(f"Plant {self.key!r}", f"depletion fraction p must be in {list(self.DEPLETION_LIMITS)}")

    def stage(self, day) -> np.ndarray:
        labels = np.array([s.value for s in GrowthStage])
        return labels[np.searchsorted(self.stages.boundaries, np.asarray(day, dtype=float), side="right")]

    def crop_coefficient(self, day) -> np.ndarray:
        development, mid, late, end = self.stages.boundaries
        kc = self.kc
        return np.interp(day, [0, development, mid, late, end], [kc.initial, kc.initial, kc.mid, kc.mid, kc.end])

    def root_depth_m(self, day) -> np.ndarray:

        # perennials keep their full root system all year
        if self.perennial:
            return np.full(np.shape(day), self.root_depth_max_m, dtype=float)

        return np.interp(day, [0, self.stages.boundaries[1]], [self.root_depth_min_m, self.root_depth_max_m])

    def adjusted_depletion_fraction(self, etc_mm_day) -> np.ndarray:
        """p corrected for the evaporative demand: plants stress earlier on hot days."""
        p = self.depletion_fraction + self.DEPLETION_PER_MM * (self.REFERENCE_ETC_MM_DAY - np.asarray(etc_mm_day, dtype=float))
        return np.clip(p, *self.ADJUSTED_DEPLETION_LIMITS)

    def to_dict(self) -> dict:
        return {"key": self.key, "name": self.name, "kc": asdict(self.kc), "stages_days": asdict(self.stages),
                "root_depth_m": [self.root_depth_min_m, self.root_depth_max_m],
                "depletion_fraction": self.depletion_fraction,
                "perennial": self.perennial, "source": self.source}


@dataclass(frozen=True, slots=True, kw_only=True)
class Planting:
    """A plant placed in time. Annual crops count days from ``sown_on``; perennials (turf,
    strawberries) restart their stage curve every year on ``season_start`` (month, day)."""

    plant: Plant
    sown_on: date | None = None
    season_start: tuple[int, int] | None = None

    def __post_init__(self) -> None:

        # perennials need a yearly start
        if self.plant.perennial and self.season_start is None:
            raise ValidationError(f"Planting of {self.plant.key!r}", "perennials need season_start (month, day)")

        # annuals need a sowing date
        if not self.plant.perennial and self.sown_on is None:
            raise ValidationError(f"Planting of {self.plant.key!r}", "annual crops need sown_on")

    def days_since_planting(self, times: pd.DatetimeIndex) -> np.ndarray:
        """Fractional days at each timestamp (local calendar for perennials). Negative before sowing."""
        one_day = pd.Timedelta(days=1)

        # annuals count from one fixed date
        if not self.plant.perennial:
            return ((times - pd.Timestamp(self.sown_on, tz=times.tz)) / one_day).to_numpy(dtype=float)

        month, day = self.season_start
        this_year = pd.DatetimeIndex(pd.to_datetime({"year": times.year, "month": month, "day": day}).dt.tz_localize(times.tz))
        origin = np.where(times >= this_year, this_year, this_year - pd.DateOffset(years=1))

        return ((times - pd.DatetimeIndex(origin)) / one_day).to_numpy(dtype=float)

    def to_dict(self) -> dict:
        return {"plant": self.plant.key, "sown_on": self.sown_on.isoformat() if self.sown_on else None,
                "season_start": list(self.season_start) if self.season_start else None}

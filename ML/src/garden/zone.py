"""
zone.py
An irrigation zone: one bed behind one valve, with its soil, planting, probes and water supply.

    t = λ · 1000 · (θ_FC − θ) · Z_r · A / (E_a · Q)         [h]   valve time for a refill

Written by Diego Revilla on 12-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from core import Metadata

from .errors import DataError, ValidationError
from .plant import Planting
from .soil import Soil


class ZoneRole(StrEnum):
    TRAINING = "training"
    DEPLOYMENT = "deployment"


class IrrigationMethod(StrEnum):
    DRIP = "drip"
    MICRO_SPRINKLER = "micro_sprinkler"
    SPRINKLER = "sprinkler"
    SOAKER_HOSE = "soaker_hose"

    @property
    def typical_efficiency(self) -> float:
        """application efficiency E_a of the method"""
        return Metadata.load(__file__, "irrigation_methods")["application_efficiency"][self.value]


@dataclass(frozen=True, slots=True, kw_only=True)
class GeoPoint:
    latitude: float
    longitude: float

    def __post_init__(self) -> None:

        # outside the globe: a swapped or mistyped pair
        if not (-90 <= self.latitude <= 90 and -180 <= self.longitude <= 180):
            raise ValidationError("GeoPoint", f"invalid coordinates ({self.latitude}, {self.longitude})")


@dataclass(frozen=True, slots=True, kw_only=True)
class IrrigationSystem:
    """Valve plus emitters at a constant flow: water = open time × flow."""

    method: IrrigationMethod
    flow_l_h: float
    application_efficiency: float | None = None

    EFFICIENCY_LIMITS = (0.3, 1.0)

    def __post_init__(self) -> None:

        if self.flow_l_h <= 0:
            raise ValidationError("IrrigationSystem", "flow must be positive")

        # without a measured efficiency, use the method's typical one
        if self.application_efficiency is None:
            object.__setattr__(self, "application_efficiency", self.method.typical_efficiency)

        if not self.EFFICIENCY_LIMITS[0] <= self.application_efficiency <= self.EFFICIENCY_LIMITS[1]:
            raise ValidationError("IrrigationSystem", f"application efficiency must be in {list(self.EFFICIENCY_LIMITS)}")

    def application_rate_mm_h(self, area_m2: float) -> float:
        """water depth delivered per hour over the bed (mm/h)"""
        return self.flow_l_h / area_m2


@dataclass(frozen=True, slots=True, kw_only=True)
class SoilProbe:
    """One moisture sensor, with an optional soil temperature at the same depth."""

    depth_cm: float
    channel: str
    temperature_channel: str | None = None

    MAX_DEPTH_CM = 300

    def __post_init__(self) -> None:

        if not 0 < self.depth_cm <= self.MAX_DEPTH_CM:
            raise ValidationError("SoilProbe", f"depth must be in (0, {self.MAX_DEPTH_CM}] cm, got {self.depth_cm}")

    @property
    def label(self) -> str:
        return f"{self.depth_cm:g}cm"


class ProbeArray:
    """The probes of one zone by depth; each stands for the layer halfway to its neighbours."""

    ROOT_ZONE_COLUMN = "theta_rz"

    def __init__(self, probes: Iterable[SoilProbe]):
        self._probes = tuple(sorted(probes, key=lambda p: p.depth_cm))
        depths = [p.depth_cm for p in self._probes]

        if not self._probes:
            raise ValidationError("ProbeArray", "a zone needs at least one moisture probe")

        # two probes at one depth would overlap
        if len(set(depths)) != len(depths):
            raise ValidationError("ProbeArray", f"duplicate probe depths {depths}")

        metres = np.array(depths, dtype=float) / 100.0
        mids = (metres[1:] + metres[:-1]) / 2
        self._tops = np.concatenate([[0.0], mids])
        self._bottoms = np.concatenate([mids, [np.inf]])

    def __iter__(self) -> Iterator[SoilProbe]:
        return iter(self._probes)

    def __len__(self) -> int:
        return len(self._probes)

    @property
    def channels(self) -> list[str]:
        return [p.channel for p in self._probes]

    def layer_weights(self, root_depth_m) -> np.ndarray:
        """weights (n_times × n_probes) summing to 1 per row"""
        zr = np.atleast_1d(np.asarray(root_depth_m, dtype=float))[:, None]

        return np.clip(np.minimum(self._bottoms, zr) - self._tops, 0.0, None) / zr

    def root_zone_theta(self, readings: pd.DataFrame, root_depth_m, *, min_weight: float = 0.6) -> pd.Series:
        """thickness-weighted θ of the root zone; NaN when the probes left cover under min_weight"""
        missing = [c for c in self.channels if c not in readings]

        # every probe needs its column, even if empty
        if missing:
            raise DataError(f"probe channels not in data: {missing}")

        values = readings[self.channels].to_numpy(dtype=float)
        weights = np.broadcast_to(self.layer_weights(root_depth_m), values.shape).copy()
        weights[np.isnan(values)] = 0.0
        covered = weights.sum(axis=1)

        with np.errstate(invalid="ignore", divide="ignore"):
            theta = np.nansum(values * weights, axis=1) / covered

        theta[covered < min_weight] = np.nan

        return pd.Series(theta, index=readings.index, name=self.ROOT_ZONE_COLUMN)

    def to_list(self) -> list[dict]:
        return [asdict(p) for p in self._probes]


@dataclass(frozen=True, slots=True)
class IrrigationEvent:
    start: pd.Timestamp
    duration_s: float

    @property
    def end(self) -> pd.Timestamp:
        return self.start + pd.Timedelta(seconds=self.duration_s)


class IrrigationLog:
    """Valve openings of one zone (UTC); empty for training sites."""

    def __init__(self, events: Iterable[IrrigationEvent] = ()):
        self._events = sorted(events, key=lambda e: e.start)

        # naive timestamps would shift every opening by the local offset
        if any(e.start.tzinfo is None for e in self._events):
            raise ValidationError("IrrigationLog", "event timestamps must be timezone-aware")

    def __len__(self) -> int:
        return len(self._events)

    def __iter__(self) -> Iterator[IrrigationEvent]:
        return iter(self._events)

    @classmethod
    def from_frame(cls, frame: pd.DataFrame) -> IrrigationLog:
        """from a table with columns start (UTC) and duration_s"""
        return cls(IrrigationEvent(pd.Timestamp(r.start), float(r.duration_s)) for r in frame.itertuples())

    def seconds_per_hour(self, index: pd.DatetimeIndex) -> pd.Series:
        """valve-open seconds within each hour ending at the index timestamp"""
        out = pd.Series(0.0, index=index)
        one_hour = pd.Timedelta(hours=1)

        # spread every opening over the hours it overlaps
        for e in self._events:
            hour_end = e.start.floor("h") + one_hour

            while hour_end - one_hour < e.end:

                # hours outside the index are ignored
                if hour_end in out.index:
                    out[hour_end] += (min(e.end, hour_end) - max(e.start, hour_end - one_hour)).total_seconds()

                hour_end += one_hour

        return out


@dataclass(frozen=True, slots=True, kw_only=True)
class Zone:
    """One valve-controlled bed. Immutable: build a new zone to change it."""

    key: str
    name: str
    role: ZoneRole
    area_m2: float
    location: GeoPoint
    timezone: str
    soil: Soil
    planting: Planting
    probes: ProbeArray
    irrigation: IrrigationSystem | None = None
    soil_depth_m: float | None = None
    notes: str = ""
    tz: ZoneInfo = field(init=False, repr=False, compare=False)

    SOIL_DEPTH_LIMITS_M = (0.05, 3.0)

    def __post_init__(self) -> None:
        owner = f"Zone {self.key!r}"

        if self.area_m2 <= 0:
            raise ValidationError(owner, "area must be positive")

        if self.soil_depth_m is not None and not self.SOIL_DEPTH_LIMITS_M[0] <= self.soil_depth_m <= self.SOIL_DEPTH_LIMITS_M[1]:
            raise ValidationError(owner, f"soil depth must be in {list(self.SOIL_DEPTH_LIMITS_M)} m")

        # a bed the controller waters needs a valve
        if self.role is ZoneRole.DEPLOYMENT and self.irrigation is None:
            raise ValidationError(owner, "a deployment zone needs an irrigation system")

        try:
            object.__setattr__(self, "tz", ZoneInfo(self.timezone))
        except Exception as exc:
            raise ValidationError(owner, f"unknown timezone {self.timezone!r}") from exc

    @property
    def plant(self):
        return self.planting.plant

    def days_since_planting(self, times: pd.DatetimeIndex) -> np.ndarray:
        return self.planting.days_since_planting(times.tz_convert(self.tz))

    def root_depth_m(self, times: pd.DatetimeIndex) -> np.ndarray:
        """root depth, capped by the bed's soil depth"""
        depth = self.plant.root_depth_m(np.clip(self.days_since_planting(times), 0, None))

        return depth if self.soil_depth_m is None else np.minimum(depth, self.soil_depth_m)

    def crop_coefficient(self, times: pd.DatetimeIndex) -> np.ndarray:
        return self.plant.crop_coefficient(np.clip(self.days_since_planting(times), 0, None))

    def theta_refill(self, times: pd.DatetimeIndex, etc_mm_day=None) -> np.ndarray:
        """lower edge of the success band, corrected for demand when ETc is given"""
        p = (self.plant.adjusted_depletion_fraction(etc_mm_day) if etc_mm_day is not None
             else np.full(len(times), self.plant.depletion_fraction))

        return self.soil.theta_refill(p)

    def deficit_mm(self, theta, root_depth_m) -> np.ndarray:
        """water needed to bring the root zone back to field capacity (mm)"""
        return np.clip(1000.0 * (self.soil.theta_fc - np.asarray(theta, dtype=float)) * root_depth_m, 0, None)

    def needs_pulsing(self) -> bool:
        """true when the emitters deliver faster than the soil absorbs"""
        return (self.irrigation is not None
                and self.irrigation.application_rate_mm_h(self.area_m2) > self.soil.intake_rate_mm_h)

    def to_dict(self) -> dict:
        return {
            "key": self.key, "name": self.name, "role": self.role.value, "area_m2": self.area_m2,
            "location": asdict(self.location), "timezone": self.timezone, "soil_depth_m": self.soil_depth_m,
            "soil": self.soil.to_dict(), "planting": self.planting.to_dict(), "plant": self.plant.to_dict(),
            "probes": self.probes.to_list(),
            "irrigation": None if self.irrigation is None else {**asdict(self.irrigation),
                                                                "method": self.irrigation.method.value},
            "notes": self.notes,
        }

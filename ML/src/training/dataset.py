"""
dataset.py
Assembles the forest's training set for one zone and stores it with a
manifest that records every choice needed to rebuild or audit it.

    builder = TrainingSetBuilder(garden["darrington"], garden.binding("darrington"))
    training_set = builder.build()
    training_set.save(Path("data/training/darrington"))
    X, y = training_set.X(Split.TRAIN), training_set.y(Split.TRAIN)

Written by Diego Revilla on 12-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path

import numpy as np
import pandas as pd

from core import Paths
from garden import DataBinding, DataError, IrrigationLog, SoilCalibration, Zone, ZoneRole

from .columns import Columns, Split, TargetKind
from .features import DEFAULT_BLOCKS, BuildContext, FeatureBlock, TargetBuilder
from .forecast import ForecastView
from .quality import QualitySettings, SensorQualityControl


@dataclass(frozen=True, slots=True, kw_only=True)
class SplitSettings:
    """Chronological split. Rows whose target horizon crosses into the next period are dropped
    (the embargo), so no label of one split is a value observed in another."""

    train: float = 0.70
    validation: float = 0.15
    test: float = 0.15

    def __post_init__(self) -> None:
        if abs(self.train + self.validation + self.test - 1.0) > 1e-9 or min(asdict(self).values()) < 0:
            raise ValueError("split fractions must be non-negative and sum to 1")


class TemporalSplit:
    NAMES = Split.usable()

    def __init__(self, settings: SplitSettings, embargo_h: int):
        self.settings, self.embargo = settings, pd.Timedelta(hours=embargo_h)

    def assign(self, index: pd.DatetimeIndex) -> tuple[pd.Series, dict]:
        start, end = index.min(), index.max()
        cut1 = (start + (end - start) * self.settings.train).ceil("h")
        cut2 = (start + (end - start) * (self.settings.train + self.settings.validation)).ceil("h")
        labels = pd.Series(np.select([index < cut1, index < cut2], [Split.TRAIN, Split.VALIDATION], Split.TEST),
                           index=index, name=Columns.SPLIT)
        embargoed = ((index >= cut1 - self.embargo) & (index < cut1)) | ((index >= cut2 - self.embargo) & (index < cut2))
        labels[embargoed] = Split.EMBARGO
        bounds = {Split.TRAIN: [start, cut1], Split.VALIDATION: [cut1, cut2], Split.TEST: [cut2, end]}

        return labels, {str(k): [t.isoformat() for t in v] for k, v in bounds.items()}


@dataclass(frozen=True, slots=True, kw_only=True)
class BuildSettings:
    horizons_h: tuple[int, ...] = (6, 24, 48)
    availability_lag_h: int = 0
    quality: QualitySettings = field(default_factory=QualitySettings)
    split: SplitSettings = field(default_factory=SplitSettings)
    min_root_zone_coverage: float = 0.6

    def to_dict(self) -> dict:
        return {**asdict(self), "horizons_h": list(self.horizons_h)}


@dataclass(frozen=True, slots=True, kw_only=True)
class Manifest:
    """Everything needed to rebuild or audit a training set; stored as manifest.json."""

    VERSION = 1
    FILE = "manifest.json"
    LEAKAGE_RULE = ("forecast features use only lead columns issued at least 24·N h before the hour they describe "
                    "(training/forecast.py); targets are masked when the valve opens inside the horizon; split "
                    "boundaries carry an embargo of the longest horizon.")

    manifest_version: int
    built_at: str
    git_commit: str | None
    source_table: str
    zone: dict
    soil_calibration: dict | None
    settings: dict
    rows: dict
    period: list[str]
    split_bounds: dict
    features: dict[str, list[str]]
    targets: list[str]
    quality_flags: dict
    feature_coverage: dict[str, float]
    leakage_rule: str = LEAKAGE_RULE

    @classmethod
    def load(cls, directory: Path) -> Manifest:
        data = json.loads((directory / cls.FILE).read_text())

        # a different version may mean different columns or rules
        if data.get("manifest_version") != cls.VERSION:
            raise DataError(f"{directory}: manifest version {data.get('manifest_version')} not supported")

        return cls(**{f.name: data[f.name] for f in fields(cls) if f.name in data})

    def save(self, directory: Path) -> Path:
        path = directory / self.FILE
        path.write_text(json.dumps(asdict(self), indent=2, default=str))
        return path

    @staticmethod
    def current_commit() -> str | None:
        try:
            return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=Paths.REPO, capture_output=True,
                                  text=True, check=True).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            return None


class TrainingSet:
    """Features, targets, quality flags and split labels for one zone."""

    DATA_FILE = "dataset.parquet"

    def __init__(self, frame: pd.DataFrame, manifest: Manifest):
        self.frame, self.manifest = frame, manifest

    @property
    def feature_columns(self) -> list[str]:
        return [c for cols in self.manifest.features.values() for c in cols]

    @property
    def target_columns(self) -> list[str]:
        return self.manifest.targets

    def rows(self, split: Split | None = None) -> pd.DataFrame:

        # without a split: every row but the embargo
        if split is None:
            return self.frame[self.frame[Columns.SPLIT] != Split.EMBARGO]

        if split not in TemporalSplit.NAMES:
            raise ValueError(f"split must be one of {[str(s) for s in TemporalSplit.NAMES]}")

        return self.frame[self.frame[Columns.SPLIT] == split]

    def X(self, split: Split | None = None) -> pd.DataFrame:
        return self.rows(split)[self.feature_columns]

    def y(self, split: Split | None = None, kind: TargetKind = TargetKind.THETA) -> pd.DataFrame:
        prefix = f"{Columns.TARGET_PREFIX}{TargetKind(kind)}_"
        return self.rows(split)[[c for c in self.target_columns if c.startswith(prefix)]]

    def save(self, directory: Path) -> tuple[Path, Path]:
        directory.mkdir(parents=True, exist_ok=True)
        self.frame.to_parquet(directory / self.DATA_FILE)
        return directory / self.DATA_FILE, self.manifest.save(directory)

    @classmethod
    def load(cls, directory: Path) -> TrainingSet:
        return cls(pd.read_parquet(directory / cls.DATA_FILE), Manifest.load(directory))

    def __repr__(self) -> str:
        counts = self.frame[Columns.SPLIT].value_counts().to_dict()
        return f"TrainingSet({self.manifest.zone['key']!r}, {len(self.feature_columns)} features, {counts})"


class TrainingSetBuilder:
    """Turns a zone's hourly table into a TrainingSet."""

    def __init__(self, zone: Zone, binding: DataBinding, settings: BuildSettings = BuildSettings(),
                 blocks: tuple[FeatureBlock, ...] = DEFAULT_BLOCKS):

        # an irrigated zone's targets must be masked where the valve opened
        if zone.role is not ZoneRole.TRAINING and binding.irrigation_log is None:
            raise DataError(f"zone {zone.key!r} is irrigated: its data binding needs an irrigation_log")

        self.zone, self.binding, self.settings, self.blocks = zone, binding, settings, blocks
        self.targets = TargetBuilder(settings.horizons_h)

    def _load_table(self) -> pd.DataFrame:

        if not self.binding.table.exists():
            raise DataError(f"{self.binding.table} not found; run ML/src/build_dataset.py first")

        frame = pd.read_parquet(self.binding.table)
        w = self.binding.weather
        missing = [c for c in self.zone.probes.channels + [w.rain_mm, w.et0_mm, w.radiation_w_m2] if c not in frame]

        if not isinstance(frame.index, pd.DatetimeIndex) or frame.index.tz is None:
            raise DataError("the hourly table needs a timezone-aware DatetimeIndex")

        if missing:
            raise DataError(f"{self.binding.table.name} lacks columns {missing}")

        frame = frame.tz_convert("UTC").sort_index()
        return frame[~frame.index.duplicated(keep="last")].asfreq("h")

    def _irrigation_log(self) -> IrrigationLog:

        # training sites are never watered
        if self.binding.irrigation_log is None:
            return IrrigationLog()

        log = pd.read_csv(self.binding.irrigation_log)
        log["start"] = pd.to_datetime(log["start"], utc=True)
        return IrrigationLog.from_frame(log)

    def context(self, frame: pd.DataFrame) -> tuple[BuildContext, SoilCalibration | None]:
        zone, coverage = self.zone, self.settings.min_root_zone_coverage
        theta, qc = SensorQualityControl(zone, self.settings.quality).apply(frame)
        root_depth = zone.root_depth_m(frame.index)
        calibration = None

        # zones are immutable: the calibrated soil makes a new zone
        if self.binding.calibrate_soil:
            provisional = zone.probes.root_zone_theta(theta, root_depth, min_weight=coverage)
            calibration = SoilCalibration.from_record(provisional, frame[self.binding.weather.rain_mm], zone.soil)
            zone = replace(zone, soil=zone.soil.calibrated(calibration))

        ctx = BuildContext(
            zone=zone, weather=self.binding.weather, frame=frame, theta=theta, qc=qc,
            theta_rz=zone.probes.root_zone_theta(theta, root_depth, min_weight=coverage),
            days=zone.days_since_planting(frame.index), root_depth_m=root_depth, kc=zone.crop_coefficient(frame.index),
            irrigation_s=TargetBuilder.irrigation_seconds(self._irrigation_log(), frame.index),
            forecast=ForecastView(frame, self.binding.weather.forecast_prefix, self.settings.availability_lag_h),
        )
        return ctx, calibration

    def _features(self, ctx: BuildContext) -> tuple[pd.DataFrame, dict[str, list[str]]]:
        parts, groups = [], {}

        # blocks are independent, so check each one's output before joining
        for block in self.blocks:
            part = block.build(ctx)
            clash = set(part.columns) & {c for cols in groups.values() for c in cols}

            if not part.index.equals(ctx.index):
                raise DataError(f"{block!r} returned a misaligned index")

            if clash:
                raise DataError(f"{block!r} repeats columns {sorted(clash)}")

            groups.setdefault(block.group, []).extend(part.columns)
            parts.append(part)

        return pd.concat(parts, axis=1), groups

    def build(self) -> TrainingSet:
        ctx, calibration = self.context(self._load_table())
        features, groups = self._features(ctx)
        targets = self.targets.build(ctx)
        table = pd.concat([features, targets, ctx.qc], axis=1)
        usable = table[Columns.THETA_RZ].notna() & targets.notna().all(axis=1)
        table = table[usable]

        if table.empty:
            raise DataError("no hour has both a root-zone moisture and all targets")

        split, bounds = TemporalSplit(self.settings.split, self.targets.max_horizon).assign(table.index)
        table[Columns.SPLIT] = pd.Categorical(split, categories=[str(s) for s in Split])
        manifest = Manifest(
            manifest_version=Manifest.VERSION,
            built_at=pd.Timestamp.now(tz="UTC").isoformat(),
            git_commit=Manifest.current_commit(),
            source_table=str(self.binding.table.relative_to(Paths.REPO)),
            zone=ctx.zone.to_dict(),
            soil_calibration=calibration.to_dict() if calibration else None,
            settings=self.settings.to_dict(),
            rows={"hours_in_table": int(len(ctx.index)), "usable": int(usable.sum()),
                  **{str(k): int(v) for k, v in table[Columns.SPLIT].value_counts().items()}},
            period=[table.index.min().isoformat(), table.index.max().isoformat()],
            split_bounds=bounds,
            features=groups,
            targets=self.targets.columns(),
            quality_flags=SensorQualityControl.summary(ctx.qc),
            feature_coverage={c: round(float(table[c].notna().mean()), 4) for cols in groups.values() for c in cols},
        )
        return TrainingSet(table, manifest)

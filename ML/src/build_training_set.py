"""
build_training_set.py
Builds the soil-moisture forest's training set for one configured zone.

    python ML/src/build_training_set.py                    # darrington
    python ML/src/build_training_set.py --zone darrington --lag 6
    python ML/src/build_training_set.py --list

Writes data/training/<zone>/dataset.parquet and manifest.json.

Written by Diego Revilla on 12-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from core import Paths
from garden import DEFAULT_CONFIG, Garden, GardenError
from training import BuildSettings, TrainingSet, TrainingSetBuilder


class TrainingSetCommand:
    """Command line around TrainingSetBuilder: list zones, or build one and report it."""

    DEFAULT_ZONE = "darrington"
    SPARSE_COVERAGE = 0.95

    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.garden = Garden.load(args.config)

    def list_zones(self) -> None:

        # one line per zone, saying whether it has hourly data
        for key, zone in self.garden.items():
            data = "data" if key in self.garden.with_data() else "no data"
            print(f"{key:20s} {zone.role.value:10s} {zone.plant.name:20s} {zone.soil.name:30s} {data}")

    def build(self) -> TrainingSet:
        zone = self.args.zone
        builder = TrainingSetBuilder(self.garden[zone], self.garden.binding(zone),
                                     BuildSettings(availability_lag_h=self.args.lag))
        return builder.build()

    def report(self, training_set: TrainingSet, paths: tuple[Path, Path]) -> None:
        m = training_set.manifest
        sparse = {k: v for k, v in m.feature_coverage.items() if v < self.SPARSE_COVERAGE}
        print(training_set)
        print("\n".join(f"  {p.relative_to(Paths.REPO)}" for p in paths))
        print(f"  period {m.period[0]} to {m.period[1]}; {m.rows['usable']:,} usable of {m.rows['hours_in_table']:,} hours")

        # only zones with calibrate_soil have a calibration
        if m.soil_calibration:
            c = m.soil_calibration
            print(f"  soil calibrated from {c['events']} drainage events: θ_FC {c['theta_fc']:.3f}, θ_WP {c['theta_wp']:.3f}")

        if sparse:
            print(f"  features present in under {self.SPARSE_COVERAGE:.0%} of rows: "
                  + ", ".join(f"{k} {v:.0%}" for k, v in sparse.items()))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--zone", default=TrainingSetCommand.DEFAULT_ZONE)
    parser.add_argument("--lag", type=int, default=0, help="hours between a forecast run starting and being usable")
    parser.add_argument("--out", type=Path, default=Paths.TRAINING)
    parser.add_argument("--list", action="store_true", help="list the configured zones and exit")
    args = parser.parse_args()

    # configuration and data problems are reported, not raised
    try:
        command = TrainingSetCommand(args)

        if args.list:
            command.list_zones()
            return 0

        training_set = command.build()
    except GardenError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    command.report(training_set, training_set.save(args.out / args.zone))
    return 0


if __name__ == "__main__":
    sys.exit(main())

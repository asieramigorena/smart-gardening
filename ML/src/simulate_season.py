"""
simulate_season.py
Replays one season of recorded weather through a simulated bed under the
behavior tree and under the threshold baseline, and scores both on the
README metrics (time in band, safety floor, water used).

    python ML/src/simulate_season.py                                   # tomato bed, Darrington 2025 summer
    python ML/src/simulate_season.py --zone bilbao_lettuce --start 2025-06-01 --end 2025-08-15
    python ML/src/simulate_season.py --outage none                     # no sensor outage

The bed is a deployment zone from garden.toml, re-sown on --start so the
crop's season matches the replay; the weather (observed and forecasts as
issued) comes from a zone with a data table, Darrington by default. By
default a four-day probe outage is injected in July to exercise the
failsafe. Writes data/simulation/<zone>_<start>_<end>.json, which the
season animation reads.

Written by Diego Revilla on 27-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from pathlib import Path

import pandas as pd

from control import IrrigationController, ThresholdController
from control.simulation import HORIZONS, SeasonReplay, SimulationSettings, WeatherReplay
from garden import DEFAULT_CONFIG, Garden, GardenError
from garden.config import REPO_ROOT


def q10_offsets_from_baseline(zone_key: str) -> dict[int, float] | None:
    """Spread between the bucket baseline's 10th percentile and median on the
    real training set, so the forecaster's uncertainty is the measured one."""
    from training import Bucket, TrainingSet

    directory = REPO_ROOT / "data" / "training" / zone_key
    if not (directory / "manifest.json").exists():
        return None
    offsets = Bucket().fit(TrainingSet.load(directory)).offsets
    return {h: min(offsets[h][0.1] - offsets[h][0.5], 0.0) for h in HORIZONS if h in offsets}


def node_ids(tree: dict) -> dict[str, int]:
    names: dict[str, int] = {}

    def walk(node):
        names.setdefault(node["name"], len(names))
        for child in node.get("children", ()):
            walk(child)

    walk(tree)
    return names


def export(run, ids: dict[str, int]) -> dict:
    f = run.frame
    rnd = lambda s, d=4: [None if pd.isna(v) else round(float(v), d) for v in s]  # noqa: E731
    return {
        "controller": run.controller, "metrics": run.metrics, "tree": run.tree,
        "theta": rnd(f["theta"]), "theta_obs": rnd(f["theta_obs"]), "q10_24h": rnd(f["q10_24h"]),
        "litres": rnd(f["litres"], 2), "rule": list(f["rule"]),
        "ks": rnd(f["ks"], 3), "drainage_mm": rnd(f["drainage"], 3),
        # each decision's path: [node id, 1 for success / 0 for failure] in tick order
        "path": [[[ids[name], int(status == "success")] for name, status in trace] for trace in f["trace"]],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--zone", default="bilbao_tomatoes", help="deployment zone to simulate")
    parser.add_argument("--weather", default="darrington", help="zone whose data table supplies the weather")
    parser.add_argument("--start", default="2025-05-01")
    parser.add_argument("--end", default="2025-09-30")
    parser.add_argument("--outage", default="2025-07-14,2025-07-18",
                        help="probe outage as start,end; 'none' for no outage")
    parser.add_argument("--out", type=Path, default=REPO_ROOT / "data" / "simulation")
    args = parser.parse_args()

    try:
        garden = Garden.load(DEFAULT_CONFIG)
        zone = garden[args.zone]
        if not zone.plant.perennial:
            zone = replace(zone, planting=replace(zone.planting, sown_on=pd.Timestamp(args.start).date()))
        binding = garden.binding(args.weather)
        table = pd.read_parquet(REPO_ROOT / binding.table)
        weather = WeatherReplay.from_table(table, binding.weather.rain_mm, binding.weather.et0_mm,
                                           args.start, f"{args.end} 23:00")
        outages = () if args.outage == "none" else (tuple(args.outage.split(",")),)
        offsets = q10_offsets_from_baseline(args.weather)
        settings = SimulationSettings(outages=outages, **({"q10_offsets": offsets} if offsets else {}))
        replay = SeasonReplay(zone, weather, settings)
        runs = [replay.run(IrrigationController(zone)), replay.run(ThresholdController(zone))]
    except GardenError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    tree_run, base_run = runs
    metrics = pd.DataFrame({r.controller: r.metrics for r in runs})
    print(f"{zone.name} ({zone.plant.name}, {zone.soil.name}), weather {args.weather} {args.start} to {args.end}")
    print(f"10th-percentile offsets: {settings.q10_offsets}")
    with pd.option_context("display.float_format", "{:.3f}".format):
        print(metrics)
    ratio = tree_run.metrics["water_l"] / base_run.metrics["water_l"] if base_run.metrics["water_l"] else float("nan")
    print(f"\nwater relative to the threshold controller: {ratio:.1%}")

    ids = {name: i for i, name in enumerate({**node_ids(tree_run.tree), **node_ids(base_run.tree)})}
    f = tree_run.frame
    payload = {
        "zone": {"key": zone.key, "name": zone.name, "plant": zone.plant.name, "soil": zone.soil.name,
                 "area_m2": zone.area_m2, "theta_fc": zone.soil.theta_fc, "theta_wp": zone.soil.theta_wp,
                 "theta_sat": zone.soil.theta_sat, "flow_l_h": zone.irrigation.flow_l_h},
        "weather_source": args.weather, "outages": [list(o) for o in outages],
        "q10_offsets": {str(h): v for h, v in settings.q10_offsets.items()},
        "time": [t.isoformat() for t in f.index], "node_names": list(ids),
        "theta_refill": [round(float(v), 4) for v in f["theta_refill"]],
        "rain_mm": [round(float(v), 2) for v in f["rain_mm"]], "et0_mm": [round(float(v), 3) for v in f["et0_mm"]],
        "fc_rain_24h_mm": [round(float(v), 2) for v in f["fc_rain_24h_mm"]],
        "fault": [bool(v) for v in f["fault"]],
        "runs": [export(r, ids) for r in runs], "water_ratio": ratio,
    }
    args.out.mkdir(parents=True, exist_ok=True)
    out = args.out / f"{zone.key}_{args.start}_{args.end}.json"
    out.write_text(json.dumps(payload, separators=(",", ":")))
    print(f"\n  {out.relative_to(REPO_ROOT)} ({out.stat().st_size / 1e6:.1f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

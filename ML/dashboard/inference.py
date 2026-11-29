"""
inference.py
Runs the irrigation behavior tree for the dashboard's Controller tab. For a
bed and an hour it builds the `Observation` the controller would have had
(root-zone θ, probe flags, forecasts as issued, the valve log), predicts θ at
+6/24/48 h with the shared `BucketForecaster` (the stand-in for the forest),
ticks the tree and returns the decision, its path and the context to draw.

    engine = InferenceEngine(data_dir)
    engine.options()                                        # sites, beds, hours, default settings
    engine.infer({"site": "darrington", "bed": "darrington", "time": "latest", "refill_fraction": "0.8"})

Sites and where their θ comes from:

    darrington  USCRN probes at 5–100 cm after the training pipeline's QC; soil limits
                calibrated from the record (training manifest). The station has no valve,
                so a hypothetical drip line is added and flagged as such.
    bilbao      ERA5-Land model soil moisture (0–7, 7–28, 28–100 cm) used as three
                pseudo-probes, until the beds' probes are installed. Beds from garden.toml.

Written by Diego Revilla on 28-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

import json
import math
import sys
import threading
from dataclasses import asdict, fields, replace
from pathlib import Path

import numpy as np
import pandas as pd

ML = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ML / "src"))

from control import (Action, BucketForecaster, Condition, Controller, ControllerSettings,  # noqa: E402
                     IrrigationController, Node, Observation, Selector, Sequence, sensors_unhealthy)
from garden import (DEFAULT_CONFIG, DataError, Garden, IrrigationMethod, IrrigationSystem, ProbeArray,  # noqa: E402
                    SoilCalibration, SoilProbe, ValidationError, ZoneRole)
from training import SensorQualityControl, TrainingSet  # noqa: E402
from training.forecast import ForecastView  # noqa: E402

REPO = ML.parent
HORIZONS = (6, 24, 48)
PAST_H, AHEAD_H = 96, 72
HYPOTHETICAL_DRIP = IrrigationSystem(method=IrrigationMethod.DRIP, flow_l_h=8.0)   # 1 m², 8 mm/h



class ThresholdController(Controller):
    """The README's baseline, shown next to the tree's decision: refill to
    field capacity whenever θ < θ_refill, holding only on a sensor fault."""

    def build(self) -> Node:
        return Selector("threshold", [
            Sequence("sensor fault", [Condition("sensors unhealthy", sensors_unhealthy),
                                      Action("hold: sensor fault", lambda bb: bb.hold("sensor fault"))]),
            Sequence("below refill", [
                Condition("θ < θ_refill", lambda bb: bb.theta < bb.theta_refill),
                Action("refill to θ_FC", lambda bb: bb.irrigate_mm("threshold refill", bb.planned_dose_mm(1.0)))]),
            Action("hold", lambda bb: bb.hold("no need")),
        ])


def describe(node: Node) -> dict:
    """The tree's shape as nested dicts, for the tab to draw."""
    out = {"name": node.name, "kind": type(node).__name__.lower()}
    children = getattr(node, "children", ())
    if children:
        out["children"] = [describe(c) for c in children]
    return out


def q10_offsets_from_training_set(directory: Path) -> dict[int, float] | None:
    """Spread between the 10th percentile and the median of the bucket
    projection's train-split errors, so the forecaster's uncertainty is the
    measured one (the same numbers ML/notebooks/baselines.ipynb reports)."""
    if not (directory / "manifest.json").exists():
        return None
    ts = TrainingSet.load(directory)
    X, y = ts.X("train"), ts.y("train", kind="theta")
    out = {}
    for h in HORIZONS:
        if f"y_theta_rz_{h}h" in y and f"theta_bucket_{h}h" in X:
            r = (y[f"y_theta_rz_{h}h"] - X[f"theta_bucket_{h}h"]).dropna()
            if not r.empty:
                out[h] = min(float(r.quantile(0.1) - r.quantile(0.5)), 0.0)
    return out or None


SITES = {
    "darrington": {"label": "Darrington, WA (USCRN probes)", "series": "series_darrington.json",
                   "rain": "precip_mm", "et0": "om_et0_fao_evapotranspiration", "moisture": "probes"},
    "bilbao": {"label": "Bilbao (ERA5-Land soil moisture)", "series": "series_bilbao.json",
               "rain": "precipitation", "et0": "et0_fao_evapotranspiration", "moisture": "model"},
}
MODEL_PROBES = [SoilProbe(depth_cm=4, channel="soil_moisture_0_to_7cm"),
                SoilProbe(depth_cm=17, channel="soil_moisture_7_to_28cm"),
                SoilProbe(depth_cm=64, channel="soil_moisture_28_to_100cm")]

# Settings the tab may change, with the bounds its sliders use.
TUNABLE = {
    "refill_fraction": (0.5, 1.0, 0.05), "lookahead_h": (6, 48, 6), "min_interval_h": (0, 24, 1),
    "emergency_margin": (0.01, 0.08, 0.005), "rain_cover_fraction": (0.3, 1.0, 0.05),
    "blind_after_h": (12, 120, 6), "soak_minutes": (15, 90, 5),
}


class InferenceError(ValueError):
    """A request the engine cannot answer (unknown site, no data at that hour)."""


def _finite(v) -> float | None:
    return float(v) if v is not None and np.isfinite(v) else None


class SiteData:
    """One site's hourly record with the forecast windows precomputed."""

    def __init__(self, path: Path, spec: dict):
        raw = json.loads(path.read_text())
        index = pd.date_range(pd.Timestamp(raw["t0"], unit="s", tz="UTC"), periods=raw["n"], freq="h")
        self.frame = pd.DataFrame({k: np.array(v, dtype=float) for k, v in raw["cols"].items()}, index=index)
        self.spec = spec
        view = ForecastView(self.frame)
        self.view = view
        self.fc_rain = {h: view.window("precipitation", h).to_numpy() for h in HORIZONS}
        self.fc_et0 = {h: view.window("et0_fao_evapotranspiration", h).to_numpy() for h in HORIZONS}
        self.fc_prob = (view.window("precipitation_probability", 24, how="max").to_numpy()
                        if "precipitation_probability" in view.leads else None)
        self.rain = self.frame[spec["rain"]].to_numpy()
        self.et0 = self.frame[spec["et0"]].to_numpy()

    def forecast_hourly(self, variable: str, t: int, hours: int) -> list[float | None]:
        """Forecast for t+1 … t+hours as known at t (the lead each hour needs)."""
        out = []
        for k in range(1, hours + 1):
            if t + k >= len(self.frame) or k > self.view.max_horizon(variable):
                out.append(None)
                continue
            column = f"fc_{variable}_lead{self.view.lead_for(variable, k)}d"
            out.append(_finite(self.frame[column].iloc[t + k]))
        return out


class BedState:
    """A bed on a site: its zone, root-zone θ and probe flags along the record."""

    def __init__(self, zone, site: SiteData, hypothetical_valve: bool):
        self.zone, self.site, self.hypothetical_valve = zone, site, hypothetical_valve
        idx = site.frame.index
        self.root_depth = zone.root_depth_m(idx)
        self.kc = zone.crop_coefficient(idx)
        self.days = zone.days_since_planting(idx)
        if site.spec["moisture"] == "probes":
            clean, masks = SensorQualityControl(zone).apply(site.frame)
            self.flags = {p.label: masks[f"qc_{p.label}"].to_numpy() for p in zone.probes}
        else:
            clean = site.frame[zone.probes.channels]
            self.flags = {p.label: np.zeros(len(idx), dtype=int) for p in zone.probes}
        self.theta = zone.probes.root_zone_theta(clean, self.root_depth).to_numpy()
        complete = np.isfinite(self.theta) & np.isfinite(site.fc_rain[48]) & np.isfinite(site.fc_et0[48])
        self.valid = np.flatnonzero(complete)
        if not len(self.valid):
            raise DataError(f"{zone.key}: no hour has both θ and complete forecasts")


class InferenceEngine:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.garden = Garden.load(DEFAULT_CONFIG)
        self._lock = threading.Lock()
        self._sites: dict[str, SiteData] = {}
        self._beds: dict[tuple[str, str], BedState] = {}
        self._offsets = None

    # ------------------------------------------------------------------ setup
    def beds_for(self, site: str) -> dict[str, dict]:
        if site == "darrington":
            return {"darrington": {"label": "USCRN grassland (hypothetical drip valve)", "hypothetical_valve": True}}
        return {key: {"label": zone.name, "hypothetical_valve": False} for key, zone in self.garden.items()
                if zone.role is ZoneRole.DEPLOYMENT and zone.irrigation is not None}

    def _zone(self, site: str, bed: str):
        if bed not in self.beds_for(site):
            raise InferenceError(f"bed {bed!r} is not available for site {site!r}")
        zone = self.garden[bed]
        if site == "darrington":
            manifest = REPO / "data" / "training" / "darrington" / "manifest.json"
            if manifest.exists():
                cal = json.loads(manifest.read_text()).get("soil_calibration")
                if cal:
                    zone = replace(zone, soil=zone.soil.calibrated(SoilCalibration(**cal)))
            return replace(zone, irrigation=HYPOTHETICAL_DRIP)
        return replace(zone, probes=ProbeArray(MODEL_PROBES))

    def site(self, key: str) -> SiteData:
        if key not in SITES:
            raise InferenceError(f"unknown site {key!r}; have {', '.join(SITES)}")
        with self._lock:
            if key not in self._sites:
                path = self.data_dir / SITES[key]["series"]
                if not path.exists():
                    raise InferenceError(f"{path.name} is missing; run ML/dashboard/build_dashboard_data.py")
                self._sites[key] = SiteData(path, SITES[key])
            return self._sites[key]

    def bed(self, site: str, bed: str) -> BedState:
        data = self.site(site)
        with self._lock:
            if (site, bed) not in self._beds:
                self._beds[(site, bed)] = BedState(self._zone(site, bed), data, site == "darrington")
            return self._beds[(site, bed)]

    def q10_offsets(self) -> dict[int, float] | None:
        """Spread of the bucket projection on the Darrington training set."""
        if self._offsets is None:
            try:
                self._offsets = q10_offsets_from_training_set(REPO / "data" / "training" / "darrington") or {}
            except Exception:   # no training set built: fall back to the forecaster's defaults
                self._offsets = {}
        return self._offsets or None

    # ------------------------------------------------------------------ API
    def options(self) -> dict:
        defaults = asdict(ControllerSettings())
        sites = {}
        for key, spec in SITES.items():
            entry = {"label": spec["label"], "beds": self.beds_for(key), "available": (self.data_dir / spec["series"]).exists()}
            sites[key] = entry
        return {"sites": sites, "settings": {k: {"value": defaults[k], "min": lo, "max": hi, "step": step}
                                             for k, (lo, hi, step) in TUNABLE.items()}}

    def infer(self, q: dict) -> dict:
        site_key = q.get("site", "darrington")
        beds = self.beds_for(site_key) if site_key in SITES else {}
        bed_key = q.get("bed") or next(iter(beds), "")
        state = self.bed(site_key, bed_key)
        data, zone = state.site, state.zone
        t = self._hour(state, q.get("time", "latest"))
        settings = self._settings(q)
        idx = data.frame.index

        fault = q.get("fault") in ("1", "true", "on")
        outage_h = int(_num(q, "outage_hours", 72, 1, 24 * 14))
        theta_now = _num(q, "theta", None, 0.0, 0.9) if q.get("theta") not in (None, "") else float(state.theta[t])
        since_irrigation = _num(q, "hours_since_irrigation", math.inf, 0, 1e6) if q.get("hours_since_irrigation") not in (None, "") else math.inf

        kc, zr = float(state.kc[t]), float(state.root_depth[t])
        windows = lambda arr: {h: _finite(arr[h][t]) for h in HORIZONS}  # noqa: E731
        forecaster = BucketForecaster(zone.soil, self.q10_offsets())
        predictions = {} if fault else forecaster.predict(theta_now, kc, zr, windows(data.fc_rain), windows(data.fc_et0))
        blind = None
        if fault:   # last trusted reading outage_h ago, then past observed ETc − rain
            t0 = max(t - outage_h, 0)
            past = slice(t0, t)
            blind = 1000.0 * max(zone.soil.theta_fc - float(np.nan_to_num(state.theta[t0], nan=zone.soil.theta_fc)), 0) * zr
            blind = max(blind + float(np.nansum(state.kc[past] * data.et0[past]) - np.nansum(data.rain[past])), 0.0)
        flags = ({label: 1 for label in state.flags} if fault
                 else {label: int(f[t]) for label, f in state.flags.items()})
        # the one-hour change always comes from the record: a θ override is a what-if of the level only
        change = float(state.theta[t] - state.theta[t - 1]) if t and np.isfinite(state.theta[t - 1]) and np.isfinite(state.theta[t]) else None
        obs = Observation(
            time=idx[t], theta_rz=None if fault else theta_now, probe_flags=flags,
            theta_rz_change_1h=None if fault else change,
            rain_last_1h_mm=float(np.nan_to_num(data.rain[t - 1])) if t else 0.0,
            hours_since_irrigation=since_irrigation, predictions=predictions,
            rain_next_24h_mm=float(np.nan_to_num(data.fc_rain[24][t])),
            rain_prob_max_24h=None if data.fc_prob is None else _finite(data.fc_prob[t]),
            etc_next_24h_mm=kc * float(np.nan_to_num(data.fc_et0[24][t])),
            hours_since_good_reading=float(outage_h) if fault else 0.0, blind_deficit_mm=blind)

        controller = IrrigationController(zone, settings)
        decision = controller.decide(obs)
        baseline = ThresholdController(zone, settings).decide(obs)
        bb = controller.blackboard(obs)
        lo, hi = max(t - PAST_H, 0), t
        return {
            "site": site_key, "bed": bed_key, "time": idx[t].isoformat(), "index": int(t),
            "range": {"first": idx[state.valid[0]].isoformat(), "last": idx[state.valid[-1]].isoformat(),
                      "note": "the last hours of the record lack 48 h of forecasts"},
            "zone": {"name": zone.name, "plant": zone.plant.name, "soil": zone.soil.name, "area_m2": zone.area_m2,
                     "method": zone.irrigation.method.value, "flow_l_h": zone.irrigation.flow_l_h,
                     "efficiency": zone.irrigation.application_efficiency, "hypothetical_valve": state.hypothetical_valve,
                     "moisture_source": SITES[site_key]["label"], "needs_pulsing": zone.needs_pulsing(),
                     "probes": [p.label for p in zone.probes]},
            "limits": {"theta_fc": zone.soil.theta_fc, "theta_wp": zone.soil.theta_wp, "theta_sat": zone.soil.theta_sat,
                       "theta_refill": bb.theta_refill, "floor": zone.soil.theta_wp + 0.02,
                       "emergency": zone.soil.theta_wp + settings.emergency_margin,
                       "root_depth_m": zr, "raw_mm": bb.raw_mm, "taw_mm": float(zone.soil.taw_mm(zr)), "kc": kc,
                       "stage": str(zone.plant.stage(max(float(state.days[t]), 0.0))), "day": float(state.days[t])},
            "observation": {"theta_rz": obs.theta_rz, "measured_theta": _finite(state.theta[t]),
                            "theta_overridden": q.get("theta") not in (None, ""), "probe_flags": flags,
                            "theta_change_1h": obs.theta_rz_change_1h, "rain_last_1h_mm": obs.rain_last_1h_mm,
                            "hours_since_irrigation": None if math.isinf(since_irrigation) else since_irrigation,
                            "rain_next_24h_mm": obs.rain_next_24h_mm, "rain_prob_max_24h": obs.rain_prob_max_24h,
                            "etc_next_24h_mm": obs.etc_next_24h_mm, "hours_since_good_reading": obs.hours_since_good_reading,
                            "blind_deficit_mm": blind,
                            "planned_dose_mm": bb.planned_dose_mm(settings.refill_fraction) if not fault else None},
            "predictions": {str(h): {"q10": p.q10, "q50": p.q50} for h, p in predictions.items()},
            "decision": _decision(decision),
            "baseline": _decision(baseline),
            "tree": describe(controller.root),
            "settings": {k: getattr(settings, k) for k in TUNABLE},
            "context": {
                "past_times": [i.isoformat() for i in idx[lo:hi + 1]],
                "past_theta": [_finite(v) for v in state.theta[lo:hi + 1]],
                "past_rain": [_finite(v) for v in data.rain[lo:hi + 1]],
                "fc_rain": data.forecast_hourly("precipitation", t, AHEAD_H),
                "fc_et0": data.forecast_hourly("et0_fao_evapotranspiration", t, AHEAD_H),
                "observed_rain_after": [_finite(v) for v in data.rain[t + 1:t + 1 + AHEAD_H]],
                "observed_theta_after": [_finite(v) for v in state.theta[t + 1:t + 1 + AHEAD_H]],
            },
        }

    # ------------------------------------------------------------------ helpers
    def _hour(self, state: BedState, value: str) -> int:
        valid = state.valid
        if value in (None, "", "latest"):
            return int(valid[-1])
        try:
            when = pd.Timestamp(value)
        except ValueError as exc:
            raise InferenceError(f"cannot read the time {value!r}") from exc
        when = when.tz_localize("UTC") if when.tzinfo is None else when.tz_convert("UTC")
        pos = int(state.site.frame.index.searchsorted(when, side="right")) - 1
        # nearest hour at or before `when` that has θ and complete forecasts
        before = valid[valid <= pos]
        return int(before[-1]) if len(before) else int(valid[0])

    @staticmethod
    def _settings(q: dict) -> ControllerSettings:
        kinds = {f.name: f.type for f in fields(ControllerSettings)}
        overrides = {}
        for key, (lo, hi, _) in TUNABLE.items():
            if q.get(key) not in (None, ""):
                value = _num(q, key, None, lo, hi)
                overrides[key] = int(value) if kinds[key] in ("int", int) else value
        try:
            return ControllerSettings(**overrides)
        except ValidationError as exc:
            raise InferenceError(str(exc)) from exc


def _num(q: dict, key: str, default, lo: float, hi: float) -> float:
    raw = q.get(key)
    if raw in (None, ""):
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise InferenceError(f"{key} must be a number, got {raw!r}") from exc
    if not lo <= value <= hi:
        raise InferenceError(f"{key} must be between {lo} and {hi}")
    return value


def _decision(d) -> dict:
    return {"rule": d.rule, "irrigate": d.irrigate, "valve_s": d.valve_s, "litres": d.litres,
            "pulses": [{"start_s": p.start_s, "duration_s": p.duration_s} for p in d.pulses],
            "commands": [{"start_s": c.start_s, "duration_s": c.duration_s} for c in d.commands],
            "trace": [list(step) for step in d.trace]}

"""
inference.py
Runs the irrigation behavior tree for the dashboard's Controller tab. For a bed and an hour it builds
the `Observation` the controller would have had (root-zone θ, probe flags, forecasts as issued, the
valve log), predicts θ at +6/24/48 h with the `BucketForecaster` (the stand-in for the forest), ticks
the tree and returns the decision, its path and the context to draw.

    engine = InferenceEngine(data_dir)
    engine.options()                                        # sites, beds, hours, default settings
    engine.infer({"site": "darrington", "bed": "darrington", "time": "latest", "refill_fraction": "0.8"})

Sites (metadata/sites.json) and where their θ comes from:

    darrington  USCRN probes at 5–100 cm after the training pipeline's QC; soil limits calibrated from
                the record (training manifest). The station has no valve, so a hypothetical drip line
                is added and flagged as such.
    bilbao      ERA5-Land model soil moisture (0–7, 7–28, 28–100 cm) used as three pseudo-probes,
                until the beds' probes are installed. Beds from garden.toml.

Written by Diego Revilla on 28-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

import json
import math
import sys
import threading
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from control import (Action, BucketForecaster, Condition, Controller, ControllerSettings, Decision,  # noqa: E402
                     IrrigationController, Node, Observation, Rule, Selector, Sequence, Blackboard)
from core import Metadata, Paths  # noqa: E402
from garden import (DEFAULT_CONFIG, DataError, ForecastVariable, Garden, IrrigationMethod,  # noqa: E402
                    IrrigationSystem, ProbeArray, SoilCalibration, SoilProbe, ValidationError, ZoneRole)
from training import (Aggregation, Columns, Manifest, SensorQualityControl, Split, TargetKind,  # noqa: E402
                      TrainingSet)
from training.forecast import ForecastView  # noqa: E402

SITES: dict = Metadata.load(__file__, "sites")
TUNABLE: dict = Metadata.load(__file__, "tunable_settings")


class InferenceError(ValueError):
    """A request the engine cannot answer (unknown site, no data at that hour)."""


class ThresholdController(Controller):
    """The README's baseline, shown next to the tree's decision: refill to field capacity whenever
    θ < θ_refill, holding only on a sensor fault."""

    RULE = "threshold refill"

    def build(self) -> Node:
        return Selector("threshold", [
            Sequence("sensor fault", [Condition("sensors unhealthy", Blackboard.sensors_unhealthy),
                                      Action("hold: sensor fault", lambda bb: bb.hold(Rule.SENSOR_FAULT))]),
            Sequence("below refill", [
                Condition("θ < θ_refill", lambda bb: bb.theta < bb.theta_refill),
                Action("refill to θ_FC", lambda bb: bb.irrigate_mm(self.RULE, bb.planned_dose_mm(1.0)))]),
            Action("hold", lambda bb: bb.hold(Rule.NO_NEED)),
        ])


class Query:
    """The request's parameters, parsed and range-checked."""

    TRUE = ("1", "true", "on")
    LATEST = "latest"
    DEFAULT_SITE = "darrington"
    MAX_OUTAGE_H = 24 * 14
    DEFAULT_OUTAGE_H = 72
    THETA_LIMITS = (0.0, 0.9)

    def __init__(self, q: dict):
        self.q = q

    def given(self, key: str) -> bool:
        return self.q.get(key) not in (None, "")

    def text(self, key: str, default: str = "") -> str:
        return self.q.get(key) or default

    def flag(self, key: str) -> bool:
        return self.q.get(key) in self.TRUE

    def number(self, key: str, default, lo: float, hi: float) -> float:

        # an absent parameter takes the default
        if not self.given(key):
            return default

        try:
            value = float(self.q[key])
        except ValueError as exc:
            raise InferenceError(f"{key} must be a number, got {self.q[key]!r}") from exc

        if not lo <= value <= hi:
            raise InferenceError(f"{key} must be between {lo} and {hi}")

        return value

    def settings(self) -> ControllerSettings:
        kinds = {f.name: f.type for f in fields(ControllerSettings)}
        overrides = {}

        # only the tunable settings the request sets; integers stay integers
        for key, bounds in TUNABLE.items():
            if self.given(key):
                value = self.number(key, None, bounds["min"], bounds["max"])
                overrides[key] = int(value) if kinds[key] in ("int", int) else value

        try:
            return ControllerSettings(**overrides)
        except ValidationError as exc:
            raise InferenceError(str(exc)) from exc


class SiteData:
    """One site's hourly record with the forecast windows precomputed."""

    HORIZONS = (6, 24, 48)
    RAIN_PROBABILITY_WINDOW_H = 24

    def __init__(self, path: Path, spec: dict):
        raw = json.loads(path.read_text())
        index = pd.date_range(pd.Timestamp(raw["t0"], unit="s", tz="UTC"), periods=raw["n"], freq="h")
        self.frame = pd.DataFrame({k: np.array(v, dtype=float) for k, v in raw["cols"].items()}, index=index)
        self.spec = spec
        self.view = ForecastView(self.frame)
        self.fc_rain = {h: self.view.window(ForecastVariable.RAIN, h).to_numpy() for h in self.HORIZONS}
        self.fc_et0 = {h: self.view.window(ForecastVariable.ET0, h).to_numpy() for h in self.HORIZONS}
        self.fc_prob = (self.view.window(ForecastVariable.RAIN_PROBABILITY, self.RAIN_PROBABILITY_WINDOW_H,
                                         how=Aggregation.MAX).to_numpy()
                        if ForecastVariable.RAIN_PROBABILITY in self.view.leads else None)
        self.rain = self.frame[spec["rain"]].to_numpy()
        self.et0 = self.frame[spec["et0"]].to_numpy()

    def forecast_hourly(self, variable: str, t: int, hours: int) -> list[float | None]:
        """Forecast for t+1 … t+hours as known at t (the lead each hour needs)."""
        out = []

        # hours past the record or beyond the stored leads have no forecast
        for k in range(1, hours + 1):
            if t + k >= len(self.frame) or k > self.view.max_horizon(variable):
                out.append(None)
                continue

            column = Columns.forecast(self.view.prefix, variable, self.view.lead_for(variable, k))
            out.append(finite(self.frame[column].iloc[t + k]))

        return out


class BedState:
    """A bed on a site: its zone, root-zone θ and probe flags along the record."""

    PROBES = "probes"

    def __init__(self, zone, site: SiteData, hypothetical_valve: bool):
        idx = site.frame.index
        self.zone, self.site, self.hypothetical_valve = zone, site, hypothetical_valve
        self.root_depth = zone.root_depth_m(idx)
        self.kc = zone.crop_coefficient(idx)
        self.days = zone.days_since_planting(idx)

        # real probes go through the training QC; model columns have no faults to flag
        if site.spec["moisture"] == self.PROBES:
            clean, masks = SensorQualityControl(zone).apply(site.frame)
            self.flags = {p.label: masks[Columns.qc(p.label)].to_numpy() for p in zone.probes}
        else:
            clean = site.frame[zone.probes.channels]
            self.flags = {p.label: np.zeros(len(idx), dtype=int) for p in zone.probes}

        self.theta = zone.probes.root_zone_theta(clean, self.root_depth).to_numpy()
        longest = SiteData.HORIZONS[-1]
        self.valid = np.flatnonzero(np.isfinite(self.theta) & np.isfinite(site.fc_rain[longest])
                                    & np.isfinite(site.fc_et0[longest]))

        if not len(self.valid):
            raise DataError(f"{zone.key}: no hour has both θ and complete forecasts")


@dataclass(frozen=True, slots=True)
class DecisionView:
    rule: str
    irrigate: bool
    valve_s: float
    litres: float
    pulses: list[dict]
    commands: list[dict]
    trace: list[list[str]]

    @classmethod
    def of(cls, d: Decision) -> DecisionView:
        return cls(rule=d.rule, irrigate=d.irrigate, valve_s=d.valve_s, litres=d.litres,
                   pulses=[asdict(p) for p in d.pulses], commands=[asdict(c) for c in d.commands],
                   trace=[list(step) for step in d.trace])


@dataclass(frozen=True, slots=True)
class ZoneView:
    name: str
    plant: str
    soil: str
    area_m2: float
    method: str
    flow_l_h: float
    hypothetical_valve: bool
    moisture_source: str


@dataclass(frozen=True, slots=True)
class LimitsView:
    theta_fc: float
    theta_wp: float
    theta_refill: float
    floor: float
    root_depth_m: float
    raw_mm: float
    taw_mm: float
    kc: float
    stage: str
    day: float


@dataclass(frozen=True, slots=True)
class ObservationView:
    theta_rz: float | None
    measured_theta: float | None
    theta_overridden: bool
    probe_flags: dict[str, int]
    theta_change_1h: float | None
    hours_since_irrigation: float | None
    rain_next_24h_mm: float
    rain_prob_max_24h: float | None
    etc_next_24h_mm: float | None
    hours_since_good_reading: float
    blind_deficit_mm: float | None
    planned_dose_mm: float | None


@dataclass(frozen=True, slots=True)
class ContextView:
    past_times: list[str]
    past_theta: list[float | None]
    past_rain: list[float | None]
    fc_rain: list[float | None]
    observed_theta_after: list[float | None]


@dataclass(frozen=True, slots=True)
class Inference:
    """One answer of /api/infer."""

    site: str
    bed: str
    time: str
    range: dict[str, str]
    zone: ZoneView
    limits: LimitsView
    observation: ObservationView
    predictions: dict[str, dict[str, float]]
    decision: DecisionView
    baseline: DecisionView
    tree: dict
    context: ContextView


def finite(v) -> float | None:
    return float(v) if v is not None and np.isfinite(v) else None


def describe(node: Node) -> dict:
    """The tree's shape as nested dicts, for the tab to draw."""
    out = {"name": node.name, "kind": type(node).__name__.lower()}
    children = getattr(node, "children", ())

    # leaves have no children key
    if children:
        out["children"] = [describe(c) for c in children]

    return out


class InferenceEngine:
    PAST_H, AHEAD_H = 96, 72
    FLOOR_MARGIN = 0.02             # README safety floor: θ_WP + 0.02
    FAULT_FLAG = 1
    RANGE_NOTE = "the last hours of the record lack 48 h of forecasts"

    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.garden = Garden.load(DEFAULT_CONFIG)
        self._lock = threading.Lock()
        self._sites: dict[str, SiteData] = {}
        self._beds: dict[tuple[str, str], BedState] = {}
        self._offsets = None

    @staticmethod
    def q10_offsets_from_training_set(directory: Path) -> dict[int, float] | None:
        """Spread between the 10th percentile and the median of the bucket projection's train-split
        errors (the numbers ML/notebooks/baselines.ipynb reports)."""

        # no training set built yet
        if not (directory / Manifest.FILE).exists():
            return None

        ts = TrainingSet.load(directory)
        X, y = ts.X(Split.TRAIN), ts.y(Split.TRAIN, kind=TargetKind.THETA)
        out = {}

        # horizons the training set has, and that have errors left after dropping gaps
        for h in SiteData.HORIZONS:
            target, bucket = Columns.target(TargetKind.THETA, h), Columns.bucket(h)

            if target in y and bucket in X:
                r = (y[target] - X[bucket]).dropna()

                if not r.empty:
                    out[h] = min(float(r.quantile(0.1) - r.quantile(0.5)), 0.0)

        return out or None

    def beds_for(self, site: str) -> dict[str, dict]:

        # sites with fixed beds list them in metadata; the others use the garden's deployment beds
        if "beds" in SITES[site]:
            return SITES[site]["beds"]

        return {key: {"label": zone.name, "hypothetical_valve": False} for key, zone in self.garden.items()
                if zone.role is ZoneRole.DEPLOYMENT and zone.irrigation is not None}

    def _zone(self, site: str, bed: str):
        spec = SITES[site]

        if bed not in self.beds_for(site):
            raise InferenceError(f"bed {bed!r} is not available for site {site!r}")

        zone = self.garden[bed]

        # a site with model soil moisture reads it through pseudo-probes
        if "model_probes" in spec:
            return replace(zone, probes=ProbeArray(SoilProbe(**p) for p in spec["model_probes"]))

        manifest = Paths.TRAINING / spec["training_set"] / Manifest.FILE

        # the training pipeline's calibrated limits, when it has run
        if manifest.exists() and (calibration := Manifest.load(manifest.parent).soil_calibration):
            zone = replace(zone, soil=zone.soil.calibrated(SoilCalibration(**calibration)))

        valve = spec["hypothetical_valve"]
        return replace(zone, irrigation=IrrigationSystem(method=IrrigationMethod(valve["method"]), flow_l_h=valve["flow_l_h"]))

    def site(self, key: str) -> SiteData:

        if key not in SITES:
            raise InferenceError(f"unknown site {key!r}; have {', '.join(SITES)}")

        # one load per site, shared by the server's threads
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
                self._beds[(site, bed)] = BedState(self._zone(site, bed), data, "hypothetical_valve" in SITES[site])

            return self._beds[(site, bed)]

    def q10_offsets(self) -> dict[int, float] | None:
        """The Darrington spread, measured once; None falls back to the forecaster's defaults."""

        if self._offsets is None:
            try:
                self._offsets = self.q10_offsets_from_training_set(Paths.TRAINING / SITES[Query.DEFAULT_SITE]["training_set"]) or {}
            except Exception:
                self._offsets = {}

        return self._offsets or None

    def options(self) -> dict:
        defaults = asdict(ControllerSettings())
        return {
            "sites": {key: {"label": spec["label"], "beds": self.beds_for(key),
                            "available": (self.data_dir / spec["series"]).exists()} for key, spec in SITES.items()},
            "settings": {k: {"value": defaults[k], **bounds} for k, bounds in TUNABLE.items()},
        }

    def _hour(self, state: BedState, value: str) -> int:
        valid = state.valid

        if value in (None, "", Query.LATEST):
            return int(valid[-1])

        try:
            when = pd.Timestamp(value)
        except ValueError as exc:
            raise InferenceError(f"cannot read the time {value!r}") from exc

        when = when.tz_localize("UTC") if when.tzinfo is None else when.tz_convert("UTC")
        before = valid[valid <= int(state.site.frame.index.searchsorted(when, side="right")) - 1]

        # the nearest hour at or before `when` with θ and complete forecasts
        return int(before[-1]) if len(before) else int(valid[0])

    @staticmethod
    def blind_deficit(state: BedState, t: int, outage_h: int, zr: float) -> float:
        """Deficit at the last trusted reading, outage_h ago, plus past observed ETc − rain."""
        soil, data = state.zone.soil, state.site
        t0 = max(t - outage_h, 0)
        past = slice(t0, t)
        start = 1000.0 * max(soil.theta_fc - float(np.nan_to_num(state.theta[t0], nan=soil.theta_fc)), 0) * zr

        return max(start + float(np.nansum(state.kc[past] * data.et0[past]) - np.nansum(data.rain[past])), 0.0)

    def infer(self, raw: dict) -> dict:
        q = Query(raw)
        site_key = q.text("site", Query.DEFAULT_SITE)
        bed_key = q.text("bed") or next(iter(self.beds_for(site_key) if site_key in SITES else {}), "")
        state = self.bed(site_key, bed_key)
        data, zone, idx = state.site, state.zone, state.site.frame.index
        t = self._hour(state, q.text("time", Query.LATEST))
        settings = q.settings()
        fault = q.flag("fault")
        outage_h = int(q.number("outage_hours", Query.DEFAULT_OUTAGE_H, 1, Query.MAX_OUTAGE_H))
        theta_now = q.number("theta", None, *Query.THETA_LIMITS) if q.given("theta") else float(state.theta[t])
        since_irrigation = q.number("hours_since_irrigation", math.inf, 0, 1e6)
        kc, zr = float(state.kc[t]), float(state.root_depth[t])
        window = {h: finite(data.fc_rain[h][t]) for h in SiteData.HORIZONS}, {h: finite(data.fc_et0[h][t]) for h in SiteData.HORIZONS}
        predictions = {} if fault else BucketForecaster(zone.soil, self.q10_offsets()).predict(theta_now, kc, zr, *window)
        blind = self.blind_deficit(state, t, outage_h, zr) if fault else None
        flags = {label: self.FAULT_FLAG if fault else int(f[t]) for label, f in state.flags.items()}

        # the one-hour change always comes from the record: a θ override is a what-if of the level only
        change = None
        if t and np.isfinite(state.theta[t - 1]) and np.isfinite(state.theta[t]):
            change = float(state.theta[t] - state.theta[t - 1])

        obs = Observation(
            time=idx[t], theta_rz=None if fault else theta_now, probe_flags=flags,
            theta_rz_change_1h=None if fault else change,
            rain_last_1h_mm=float(np.nan_to_num(data.rain[t - 1])) if t else 0.0,
            hours_since_irrigation=since_irrigation, predictions=predictions,
            rain_next_24h_mm=float(np.nan_to_num(data.fc_rain[24][t])),
            rain_prob_max_24h=None if data.fc_prob is None else finite(data.fc_prob[t]),
            etc_next_24h_mm=kc * float(np.nan_to_num(data.fc_et0[24][t])),
            hours_since_good_reading=float(outage_h) if fault else 0.0, blind_deficit_mm=blind)
        controller = IrrigationController(zone, settings)
        bb = controller.blackboard(obs)
        past, ahead = slice(max(t - self.PAST_H, 0), t + 1), slice(t + 1, t + 1 + self.AHEAD_H)

        result = Inference(
            site=site_key, bed=bed_key, time=idx[t].isoformat(),
            range={"first": idx[state.valid[0]].isoformat(), "last": idx[state.valid[-1]].isoformat(), "note": self.RANGE_NOTE},
            zone=ZoneView(name=zone.name, plant=zone.plant.name, soil=zone.soil.name, area_m2=zone.area_m2,
                          method=zone.irrigation.method.value, flow_l_h=zone.irrigation.flow_l_h,
                          hypothetical_valve=state.hypothetical_valve, moisture_source=SITES[site_key]["label"]),
            limits=LimitsView(theta_fc=zone.soil.theta_fc, theta_wp=zone.soil.theta_wp, theta_refill=bb.theta_refill,
                              floor=zone.soil.theta_wp + self.FLOOR_MARGIN, root_depth_m=zr,
                              raw_mm=bb.raw_mm, taw_mm=float(zone.soil.taw_mm(zr)), kc=kc,
                              stage=str(zone.plant.stage(max(float(state.days[t]), 0.0))), day=float(state.days[t])),
            observation=ObservationView(
                theta_rz=obs.theta_rz, measured_theta=finite(state.theta[t]), theta_overridden=q.given("theta"),
                probe_flags=flags, theta_change_1h=obs.theta_rz_change_1h,
                hours_since_irrigation=None if math.isinf(since_irrigation) else since_irrigation,
                rain_next_24h_mm=obs.rain_next_24h_mm, rain_prob_max_24h=obs.rain_prob_max_24h,
                etc_next_24h_mm=obs.etc_next_24h_mm, hours_since_good_reading=obs.hours_since_good_reading,
                blind_deficit_mm=blind, planned_dose_mm=None if fault else bb.planned_dose_mm(settings.refill_fraction)),
            predictions={str(h): asdict(p) for h, p in predictions.items()},
            decision=DecisionView.of(controller.decide(obs)),
            baseline=DecisionView.of(ThresholdController(zone, settings).decide(obs)),
            tree=describe(controller.root),
            context=ContextView(
                past_times=[i.isoformat() for i in idx[past]],
                past_theta=[finite(v) for v in state.theta[past]],
                past_rain=[finite(v) for v in data.rain[past]],
                fc_rain=data.forecast_hourly(ForecastVariable.RAIN, t, self.AHEAD_H),
                observed_theta_after=[finite(v) for v in state.theta[ahead]]),
        )
        return asdict(result)

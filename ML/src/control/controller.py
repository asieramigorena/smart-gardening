"""
controller.py
The irrigation behavior tree (ML/docs/README.md): turns the forest's
no-irrigation forecast, the probe health and the rain forecast into a
valve-open duration, split into cycle-and-soak pulses when the emitters
deliver faster than the soil absorbs. It is also the failsafe: every rule
above "forecast says dry" exists to stop a bad input from becoming a bad dose.

    controller = IrrigationController(garden["bilbao_lettuce"])
    decision = controller.decide(observation)
    decision.valve_s, decision.pulses, decision.rule

Rules, in priority order (the root is a Selector, so the first that applies wins):

    sensor fault        probes unhealthy → hold; after a long outage, a
                        conservative dose if the water balance says the bed is dry
    recently irrigated  the last dose is still redistributing → hold
    emergency           θ near the wilting point → full refill, rain or not
    at field capacity   θ ≥ θ_FC → hold
    forecast dry        the 10th percentile drops below θ_refill within the
                        look-ahead → hold if rain will cover the dose, else refill λ
    no need             hold

Written by Diego Revilla on 27-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field

import pandas as pd

from garden import ValidationError, Zone

from .tree import Action, Condition, Node, Selector, Sequence


# ---------------------------------------------------------------------- inputs and outputs
@dataclass(frozen=True, slots=True, kw_only=True)
class Quantiles:
    """Forecast θ_rz at one horizon, assuming no irrigation."""

    q10: float
    q50: float

    def __post_init__(self) -> None:
        if not (math.isfinite(self.q10) and math.isfinite(self.q50)):
            raise ValidationError("Quantiles", "forecast quantiles must be finite")


@dataclass(frozen=True, slots=True, kw_only=True)
class Observation:
    """What the controller knows at decision time, from production signals
    only (handbook §10): probe readings and their QC flags, forecasts as
    issued, the valve log. Never observed weather from later hours.

    `theta_rz` is None when too few probes are usable for a root-zone value.
    `probe_flags` maps each probe to its `ProbeFlag` mask (0 = healthy).
    `blind_deficit_mm` is the root-zone deficit estimated without the probes:
    the last trusted deficit plus ETc − rain − net irrigation since then (the
    valve log is known, so the controller's own doses count)."""

    time: pd.Timestamp
    theta_rz: float | None
    probe_flags: Mapping[str, int] = field(default_factory=dict)
    theta_rz_change_1h: float | None = None
    rain_last_1h_mm: float = 0.0
    hours_since_irrigation: float = math.inf
    predictions: Mapping[int, Quantiles] = field(default_factory=dict)
    rain_next_24h_mm: float = 0.0
    rain_prob_max_24h: float | None = None   # %, None where the source has none (AEMET archive, Bilbao)
    etc_next_24h_mm: float | None = None
    hours_since_good_reading: float = 0.0
    blind_deficit_mm: float | None = None

    def __post_init__(self) -> None:
        if self.time.tzinfo is None:
            raise ValidationError("Observation", "time must be timezone-aware")
        if self.theta_rz is not None and not 0.0 <= self.theta_rz <= 1.0:
            raise ValidationError("Observation", f"θ_rz {self.theta_rz} outside [0, 1]")
        if self.rain_next_24h_mm < 0 or self.rain_last_1h_mm < 0:
            raise ValidationError("Observation", "rain cannot be negative")
        if self.rain_prob_max_24h is not None and not 0 <= self.rain_prob_max_24h <= 100:
            raise ValidationError("Observation", "rain probability is a percentage in [0, 100]")
        if any(h < 1 for h in self.predictions):
            raise ValidationError("Observation", "prediction horizons must be positive hours")


@dataclass(frozen=True, slots=True, kw_only=True)
class Pulse:
    start_s: float      # offset from the decision time
    duration_s: float


@dataclass(frozen=True, slots=True, kw_only=True)
class Decision:
    valve_s: float
    litres: float
    pulses: tuple[Pulse, ...]
    rule: str
    trace: tuple[tuple[str, str], ...] = ()

    @property
    def irrigate(self) -> bool:
        return self.valve_s > 0

    @property
    def commands(self) -> tuple[Pulse, ...]:
        """The valve openings to send to the device (see `to_commands`)."""
        return to_commands(self.pulses)

    def explain(self) -> str:
        """The nodes ticked, in the order they finished."""
        return "\n".join(f"{status:8s} {name}" for name, status in self.trace)


@dataclass(frozen=True, slots=True, kw_only=True)
class ControllerSettings:
    refill_fraction: float = 0.8             # λ; 0.7–0.9 leaves room for rain (handbook §8)
    lookahead_h: int = 24                    # act on forecasts up to this horizon
    min_interval_h: float = 6.0              # let a dose redistribute before judging the probes again
    emergency_margin: float = 0.04           # θ ≤ θ_WP + this → refill now; the README floor is θ_WP + 0.02
    rain_cover_fraction: float = 0.8         # skip when expected rain ≥ this × the planned dose
    max_rise_without_water: float = 0.02     # m³/m³ in one dry hour: a fault, not physics (§9)
    min_healthy_probe_share: float = 0.5
    blind_after_h: float = 48.0              # outage length after which the water balance may irrigate
    blind_refill_fraction: float = 0.5
    soak_minutes: float = 45.0               # 30–60 min between pulses (§8)
    max_valve_s: float = 4 * 3600.0          # cap on one decision, against a runaway dose

    def __post_init__(self) -> None:
        for name in ("refill_fraction", "blind_refill_fraction", "rain_cover_fraction", "min_healthy_probe_share"):
            if not 0 < getattr(self, name) <= 1:
                raise ValidationError("ControllerSettings", f"{name} must be in (0, 1]")
        if self.lookahead_h < 1 or self.min_interval_h < 0 or self.soak_minutes <= 0 or self.max_valve_s <= 0:
            raise ValidationError("ControllerSettings", "look-ahead, interval, soak and cap must be positive")


# ---------------------------------------------------------------------- physics helpers
def seconds_for_depth(zone: Zone, depth_mm: float) -> float:
    """Valve time that puts `depth_mm` of water into the root zone (E8.2)."""
    system = zone.irrigation
    return 3600.0 * max(depth_mm, 0.0) * zone.area_m2 / (system.application_efficiency * system.flow_l_h)


def rain_covers_deficit(rain_next_24h_mm: float, rain_prob_max_24h: float | None,
                        deficit_mm: float, cover_fraction: float) -> bool:
    """Whether the rain forecast makes the planned dose unnecessary: expected
    rain (amount × probability, or the amount alone when there is no
    probability) of at least `cover_fraction` × the dose. The README's "wasted
    before rain" metric is what this saves; skipping when the rain then
    doesn't come is what it risks, which is why the emergency rule ignores it."""
    if deficit_mm <= 0:
        return True
    weight = 1.0 if rain_prob_max_24h is None else rain_prob_max_24h / 100.0
    return rain_next_24h_mm * weight >= cover_fraction * deficit_mm


def split_into_pulses(total_s: float, zone: Zone, soak_s: float) -> tuple[Pulse, ...]:
    """Cycle and soak (handbook E8.3). With application rate R above the
    soil's intake rate I, a pulse of t hours applies R·t mm while the soil
    absorbs I·(t + soak) by the end of the soak, so t_max = I · soak / (R − I).
    The run becomes the fewest equal pulses no longer than t_max, each
    followed by `soak_s`; their durations add up to `total_s`."""
    if total_s <= 0:
        return ()
    if not zone.needs_pulsing():
        return (Pulse(start_s=0.0, duration_s=float(total_s)),)
    rate, intake = zone.irrigation.application_rate_mm_h(zone.area_m2), zone.soil.intake_rate_mm_h
    t_max_s = intake * soak_s / (rate - intake)
    count = math.ceil(total_s / t_max_s - 1e-9)       # tolerance: a run of exactly k·t_max is k pulses
    each = total_s / count
    return tuple(Pulse(start_s=i * (each + soak_s), duration_s=each) for i in range(count))


COMMAND_MAX_S = 900   # docs/contracts/commands.schema.json: duration_s is an integer in 1-900


def to_commands(pulses: tuple[Pulse, ...], max_s: int = COMMAND_MAX_S) -> tuple[Pulse, ...]:
    """Pulses as the device contract accepts them: whole seconds, each pulse
    cut into back-to-back openings of at most `max_s`. The cut doesn't change
    the water applied, since there is no soak between the pieces of one pulse."""
    out = []
    for pulse in pulses:
        left, start = round(pulse.duration_s), round(pulse.start_s)
        while left > 0:
            piece = min(left, max_s)
            out.append(Pulse(start_s=float(start), duration_s=float(piece)))
            start, left = start + piece, left - piece
    return tuple(out)


# ---------------------------------------------------------------------- blackboard
@dataclass(slots=True, kw_only=True)
class Blackboard:
    """Shared state of one tick: the inputs, the zone's limits for this hour
    and the decision being written."""

    obs: Observation
    zone: Zone
    settings: ControllerSettings
    theta_refill: float
    root_depth_m: float
    raw_mm: float
    valve_s: float = 0.0
    rule: str = ""
    trace: list = field(default_factory=list)

    @property
    def theta(self) -> float:
        return self.obs.theta_rz

    def planned_dose_mm(self, refill_fraction: float) -> float:
        return refill_fraction * float(self.zone.deficit_mm(self.theta, self.root_depth_m))

    def irrigate_mm(self, rule: str, depth_mm: float) -> None:
        self.rule = rule
        self.valve_s = min(seconds_for_depth(self.zone, depth_mm), self.settings.max_valve_s)

    def hold(self, rule: str) -> None:
        self.rule, self.valve_s = rule, 0.0


# ---------------------------------------------------------------------- conditions
def sensors_unhealthy(bb: Blackboard) -> bool:
    obs, s = bb.obs, bb.settings
    if obs.theta_rz is None or not math.isfinite(obs.theta_rz):
        return True
    if obs.probe_flags:
        healthy = sum(1 for flag in obs.probe_flags.values() if flag == 0) / len(obs.probe_flags)
        if healthy < s.min_healthy_probe_share:
            return True
    # θ cannot rise without water (§9): a jump in a dry hour after no irrigation is the probe
    rose = obs.theta_rz_change_1h is not None and obs.theta_rz_change_1h > s.max_rise_without_water
    return rose and obs.rain_last_1h_mm < 0.2 and obs.hours_since_irrigation > 1


def forecast_dry(bb: Blackboard) -> bool:
    """Any 10th percentile within the look-ahead below θ_refill. Without
    forecasts it falls back to the current reading, so a missing forest
    degrades the controller into the threshold baseline instead of stopping it."""
    ahead = [q.q10 for h, q in bb.obs.predictions.items() if h <= bb.settings.lookahead_h]
    return min(ahead) < bb.theta_refill if ahead else bb.theta < bb.theta_refill


# ---------------------------------------------------------------------- controllers
class Controller:
    """Builds the tree once; `decide` ticks it with a fresh blackboard."""

    def __init__(self, zone: Zone, settings: ControllerSettings | None = None):
        if zone.irrigation is None:
            raise ValidationError(f"Zone {zone.key!r}", "the controller needs an irrigation system")
        self.zone, self.settings = zone, settings or ControllerSettings()
        self.root = self.build()

    def build(self) -> Node:
        raise NotImplementedError

    def blackboard(self, obs: Observation) -> Blackboard:
        times = pd.DatetimeIndex([obs.time])
        etc = None if obs.etc_next_24h_mm is None else [obs.etc_next_24h_mm]
        root_depth = float(self.zone.root_depth_m(times)[0])
        refill = float(self.zone.theta_refill(times, etc)[0])
        p = (self.zone.soil.theta_fc - refill) / self.zone.soil.available_water
        return Blackboard(obs=obs, zone=self.zone, settings=self.settings, theta_refill=refill,
                          root_depth_m=root_depth, raw_mm=float(self.zone.soil.raw_mm(root_depth, p)))

    def decide(self, obs: Observation) -> Decision:
        bb = self.blackboard(obs)
        self.root.tick(bb)
        pulses = split_into_pulses(bb.valve_s, self.zone, 60.0 * self.settings.soak_minutes)
        return Decision(valve_s=bb.valve_s, litres=bb.valve_s / 3600.0 * self.zone.irrigation.flow_l_h,
                        pulses=pulses, rule=bb.rule or "no rule", trace=tuple((n, st.value) for n, st in bb.trace))

    def _sensor_fault_branch(self, blind: bool) -> Node:
        s = self.settings
        hold = Action("hold: sensor fault", lambda bb: bb.hold("sensor fault"))
        if not blind:
            return Sequence("sensor fault", [Condition("sensors unhealthy", sensors_unhealthy), hold])
        blind_dose = Sequence("long outage and dry by water balance", [
            Condition(f"outage ≥ {s.blind_after_h:g} h", lambda bb: bb.obs.hours_since_good_reading >= s.blind_after_h),
            # the "recently irrigated" rule sits below this branch, so the blind dose needs its own spacing
            Condition(f"no dose for {s.min_interval_h:g} h", lambda bb: bb.obs.hours_since_irrigation >= s.min_interval_h),
            Condition("estimated deficit ≥ RAW",
                      lambda bb: bb.obs.blind_deficit_mm is not None and bb.obs.blind_deficit_mm >= bb.raw_mm),
            Action("blind dose", lambda bb: bb.irrigate_mm("blind dose", s.blind_refill_fraction * bb.obs.blind_deficit_mm)),
        ])
        return Sequence("sensor fault", [Condition("sensors unhealthy", sensors_unhealthy),
                                         Selector("without probes", [blind_dose, hold])])


class IrrigationController(Controller):
    """The README's behavior tree."""

    def build(self) -> Node:
        s = self.settings
        rain_coming = Condition("rain covers the dose", lambda bb: rain_covers_deficit(
            bb.obs.rain_next_24h_mm, bb.obs.rain_prob_max_24h, bb.planned_dose_mm(s.refill_fraction),
            s.rain_cover_fraction))
        return Selector("irrigation", [
            self._sensor_fault_branch(blind=True),
            Sequence("recently irrigated", [
                Condition(f"irrigated < {s.min_interval_h:g} h ago", lambda bb: bb.obs.hours_since_irrigation < s.min_interval_h),
                Action("hold: soaking in", lambda bb: bb.hold("recently irrigated"))]),
            Sequence("emergency", [
                Condition("θ near wilting point", lambda bb: bb.theta <= bb.zone.soil.theta_wp + s.emergency_margin),
                Action("full refill", lambda bb: bb.irrigate_mm("emergency", bb.planned_dose_mm(1.0)))]),
            Sequence("at field capacity", [
                Condition("θ ≥ θ_FC", lambda bb: bb.theta >= bb.zone.soil.theta_fc),
                Action("hold: wet", lambda bb: bb.hold("at field capacity"))]),
            Sequence("forecast dry", [
                Condition("q10 below θ_refill ahead", forecast_dry),
                Selector("dose or wait for rain", [
                    Sequence("rain coming", [rain_coming, Action("hold: rain expected", lambda bb: bb.hold("rain expected"))]),
                    Action("refill λ", lambda bb: bb.irrigate_mm("refill", bb.planned_dose_mm(s.refill_fraction))),
                ])]),
            Action("hold: no need", lambda bb: bb.hold("no need")),
        ])


class ThresholdController(Controller):
    """The README's baseline: refill to field capacity whenever θ < θ_refill.
    No forecasts and no rain skip; it keeps only the sensor-fault hold, so a
    dead probe doesn't make it flood the bed."""

    def build(self) -> Node:
        return Selector("threshold", [
            self._sensor_fault_branch(blind=False),
            Sequence("below refill", [
                Condition("θ < θ_refill", lambda bb: bb.theta < bb.theta_refill),
                Action("refill to θ_FC", lambda bb: bb.irrigate_mm("threshold refill", bb.planned_dose_mm(1.0)))]),
            Action("hold", lambda bb: bb.hold("no need")),
        ])

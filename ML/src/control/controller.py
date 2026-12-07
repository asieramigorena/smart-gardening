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

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum

import pandas as pd

from core import Paths
from garden import ValidationError, Zone

from .tree import Action, Condition, Node, Selector, Sequence


class Rule(StrEnum):
    """Which rule decided; the value is what logs and the dashboard show."""

    SENSOR_FAULT = "sensor fault"
    BLIND_DOSE = "blind dose"
    FROST_GUARD = "frost guard"
    RECENTLY_IRRIGATED = "recently irrigated"
    EMERGENCY = "emergency"
    AT_FIELD_CAPACITY = "at field capacity"
    RAIN_EXPECTED = "rain expected"
    REFILL = "refill"
    NO_NEED = "no need"
    NONE = "no rule"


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
    """What the controller knows at decision time, from production signals only (handbook §10):
    probe readings and their QC flags, forecasts as issued, the valve log.

    `theta_rz` is None when too few probes are usable for a root-zone value. `probe_flags` maps each
    probe to its `ProbeFlag` mask (0 = healthy). `blind_deficit_mm` is the root-zone deficit estimated
    without the probes: the last trusted deficit plus ETc − rain − net irrigation since then."""

    time: pd.Timestamp
    theta_rz: float | None
    probe_flags: Mapping[str, int] = field(default_factory=dict)
    theta_rz_change_1h: float | None = None
    rain_last_1h_mm: float = 0.0
    hours_since_irrigation: float = math.inf
    predictions: Mapping[int, Quantiles] = field(default_factory=dict)
    rain_next_24h_mm: float = 0.0
    rain_prob_max_24h: float | None = None   # %, None where the source has none (Bilbao's archive)
    etc_next_24h_mm: float | None = None
    hours_since_good_reading: float = 0.0
    blind_deficit_mm: float | None = None
    air_temp_c: float | None = None         # DHT11, °C; None when the sensor gave no reading in the window

    def __post_init__(self) -> None:

        # naive times would shift the crop calendar by the local offset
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
        """The valve openings to send to the device (see `Dosing.commands`)."""
        return Dosing.commands(self.pulses)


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
    dry_hour_rain_mm: float = 0.2            # less rain than this cannot explain a rise in θ
    frost_guard_c: float = 2.0               # hold at or below this air temperature (DHT11: ±2 °C)

    FRACTIONS = ("refill_fraction", "blind_refill_fraction", "rain_cover_fraction", "min_healthy_probe_share")

    def __post_init__(self) -> None:

        # every fraction is a share of something that exists
        for name in self.FRACTIONS:
            if not 0 < getattr(self, name) <= 1:
                raise ValidationError("ControllerSettings", f"{name} must be in (0, 1]")

        if self.lookahead_h < 1 or self.min_interval_h < 0 or self.soak_minutes <= 0 or self.max_valve_s <= 0:
            raise ValidationError("ControllerSettings", "look-ahead, interval, soak and cap must be positive")


class Dosing:
    """From a depth of water to valve time, pulses and device commands."""

    CONTRACT = json.loads((Paths.REPO / "docs" / "contracts" / "commands.schema.json").read_text())
    COMMAND_MAX_S: int = CONTRACT["properties"]["duration_s"]["maximum"]
    PULSE_TOLERANCE = 1e-9      # a run of exactly k·t_max is k pulses, not k + 1

    @staticmethod
    def seconds_for_depth(zone: Zone, depth_mm: float) -> float:
        """Valve time that puts `depth_mm` of water into the root zone (E8.2)."""
        system = zone.irrigation
        return 3600.0 * max(depth_mm, 0.0) * zone.area_m2 / (system.application_efficiency * system.flow_l_h)

    @staticmethod
    def rain_covers(rain_next_24h_mm: float, rain_prob_max_24h: float | None, deficit_mm: float,
                    cover_fraction: float) -> bool:
        """Whether expected rain (amount × probability, or the amount alone without a probability)
        reaches `cover_fraction` × the dose. Skipping saves water wasted before rain, and risks the
        rain not coming, which is why the emergency rule ignores it."""

        # nothing to cover
        if deficit_mm <= 0:
            return True

        weight = 1.0 if rain_prob_max_24h is None else rain_prob_max_24h / 100.0
        return rain_next_24h_mm * weight >= cover_fraction * deficit_mm

    @staticmethod
    def pulses(total_s: float, zone: Zone, soak_s: float) -> tuple[Pulse, ...]:
        """Cycle and soak (handbook E8.3). With application rate R above the soil's intake rate I,
        the longest pulse is t_max = I · soak / (R − I); the run becomes the fewest equal pulses no
        longer than t_max, each followed by `soak_s`, adding up to `total_s`."""

        if total_s <= 0:
            return ()

        # the soil keeps up with the emitters: one opening
        if not zone.needs_pulsing():
            return (Pulse(start_s=0.0, duration_s=float(total_s)),)

        rate, intake = zone.irrigation.application_rate_mm_h(zone.area_m2), zone.soil.intake_rate_mm_h
        count = math.ceil(total_s / (intake * soak_s / (rate - intake)) - Dosing.PULSE_TOLERANCE)
        each = total_s / count

        return tuple(Pulse(start_s=i * (each + soak_s), duration_s=each) for i in range(count))

    @staticmethod
    def commands(pulses: tuple[Pulse, ...], max_s: int = COMMAND_MAX_S) -> tuple[Pulse, ...]:
        """Pulses as the device contract accepts them: whole seconds, each pulse cut into back-to-back
        openings of at most `max_s`. No soak between the pieces, so the water applied is the same."""
        out = []

        # every pulse, cut into pieces the contract allows
        for pulse in pulses:
            left, start = round(pulse.duration_s), round(pulse.start_s)

            while left > 0:
                piece = min(left, max_s)
                out.append(Pulse(start_s=float(start), duration_s=float(piece)))
                start, left = start + piece, left - piece

        return tuple(out)


@dataclass(slots=True, kw_only=True)
class Blackboard:
    """Shared state of one tick: the inputs, the zone's limits for this hour and the decision being written."""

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

    def irrigate_mm(self, rule: Rule, depth_mm: float) -> None:
        self.rule = rule
        self.valve_s = min(Dosing.seconds_for_depth(self.zone, depth_mm), self.settings.max_valve_s)

    def hold(self, rule: Rule) -> None:
        self.rule, self.valve_s = rule, 0.0

    def sensors_unhealthy(self) -> bool:
        """No usable θ, too few healthy probes, or θ rising in a dry hour with no irrigation (§9)."""
        obs, s = self.obs, self.settings

        if obs.theta_rz is None or not math.isfinite(obs.theta_rz):
            return True

        # most probes flagged: the root-zone value rests on too little
        if obs.probe_flags and sum(flag == 0 for flag in obs.probe_flags.values()) / len(obs.probe_flags) < s.min_healthy_probe_share:
            return True

        rose = obs.theta_rz_change_1h is not None and obs.theta_rz_change_1h > s.max_rise_without_water
        return rose and obs.rain_last_1h_mm < s.dry_hour_rain_mm and obs.hours_since_irrigation > 1

    def frost_risk(self) -> bool:
        """true when the air is at or below the frost guard; a missing temperature is not a frost"""
        return self.obs.air_temp_c is not None and self.obs.air_temp_c <= self.settings.frost_guard_c

    def forecast_dry(self) -> bool:
        """Any 10th percentile within the look-ahead below θ_refill. Without forecasts it falls back to
        the current reading, so a missing forest degrades into the threshold rule instead of stopping."""
        ahead = [q.q10 for h, q in self.obs.predictions.items() if h <= self.settings.lookahead_h]
        return min(ahead) < self.theta_refill if ahead else self.theta < self.theta_refill


class Controller:
    """Builds the tree once; `decide` ticks it with a fresh blackboard.
    Subclasses supply `build`; `IrrigationController` is the one deployed."""

    def __init__(self, zone: Zone, settings: ControllerSettings | None = None):

        # deciding valve time needs a valve
        if zone.irrigation is None:
            raise ValidationError(f"Zone {zone.key!r}", "the controller needs an irrigation system")

        self.zone, self.settings = zone, settings or ControllerSettings()
        self.root = self.build()

    def build(self) -> Node:
        raise NotImplementedError

    def blackboard(self, obs: Observation) -> Blackboard:
        times = pd.DatetimeIndex([obs.time])
        root_depth = float(self.zone.root_depth_m(times)[0])
        refill = float(self.zone.theta_refill(times, None if obs.etc_next_24h_mm is None else [obs.etc_next_24h_mm])[0])
        p = (self.zone.soil.theta_fc - refill) / self.zone.soil.available_water

        return Blackboard(obs=obs, zone=self.zone, settings=self.settings, theta_refill=refill,
                          root_depth_m=root_depth, raw_mm=float(self.zone.soil.raw_mm(root_depth, p)))

    def decide(self, obs: Observation) -> Decision:
        bb = self.blackboard(obs)
        self.root.tick(bb)

        return Decision(valve_s=bb.valve_s, litres=bb.valve_s / 3600.0 * self.zone.irrigation.flow_l_h,
                        pulses=Dosing.pulses(bb.valve_s, self.zone, 60.0 * self.settings.soak_minutes),
                        rule=bb.rule or Rule.NONE, trace=tuple((n, st.value) for n, st in bb.trace))


class IrrigationController(Controller):
    """The README's behavior tree."""

    def sensor_fault_branch(self) -> Node:
        s = self.settings
        blind_dose = Sequence("long outage and dry by water balance", [
            Condition(f"outage ≥ {s.blind_after_h:g} h", lambda bb: bb.obs.hours_since_good_reading >= s.blind_after_h),
            Condition(f"no dose for {s.min_interval_h:g} h", lambda bb: bb.obs.hours_since_irrigation >= s.min_interval_h),
            Condition("estimated deficit ≥ RAW",
                      lambda bb: bb.obs.blind_deficit_mm is not None and bb.obs.blind_deficit_mm >= bb.raw_mm),
            Action("blind dose", lambda bb: bb.irrigate_mm(Rule.BLIND_DOSE, s.blind_refill_fraction * bb.obs.blind_deficit_mm)),
        ])

        return Sequence("sensor fault", [
            Condition("sensors unhealthy", Blackboard.sensors_unhealthy),
            Selector("without probes", [blind_dose, Action("hold: sensor fault", lambda bb: bb.hold(Rule.SENSOR_FAULT))]),
        ])

    def frost_guard_branch(self) -> Node:
        """hold while the air is near freezing; first, so not even a blind dose waters at 1 °C"""
        return Sequence("frost guard", [
            Condition(f"air ≤ {self.settings.frost_guard_c:g} °C", Blackboard.frost_risk),
            Action("hold: frost", lambda bb: bb.hold(Rule.FROST_GUARD)),
        ])

    def build(self) -> Node:
        s = self.settings
        rain_coming = Condition("rain covers the dose", lambda bb: Dosing.rain_covers(
            bb.obs.rain_next_24h_mm, bb.obs.rain_prob_max_24h, bb.planned_dose_mm(s.refill_fraction), s.rain_cover_fraction))

        return Selector("irrigation", [
            self.frost_guard_branch(),
            self.sensor_fault_branch(),
            Sequence("recently irrigated", [
                Condition(f"irrigated < {s.min_interval_h:g} h ago", lambda bb: bb.obs.hours_since_irrigation < s.min_interval_h),
                Action("hold: soaking in", lambda bb: bb.hold(Rule.RECENTLY_IRRIGATED))]),
            Sequence("emergency", [
                Condition("θ near wilting point", lambda bb: bb.theta <= bb.zone.soil.theta_wp + s.emergency_margin),
                Action("full refill", lambda bb: bb.irrigate_mm(Rule.EMERGENCY, bb.planned_dose_mm(1.0)))]),
            Sequence("at field capacity", [
                Condition("θ ≥ θ_FC", lambda bb: bb.theta >= bb.zone.soil.theta_fc),
                Action("hold: wet", lambda bb: bb.hold(Rule.AT_FIELD_CAPACITY))]),
            Sequence("forecast dry", [
                Condition("q10 below θ_refill ahead", Blackboard.forecast_dry),
                Selector("dose or wait for rain", [
                    Sequence("rain coming", [rain_coming, Action("hold: rain expected", lambda bb: bb.hold(Rule.RAIN_EXPECTED))]),
                    Action("refill λ", lambda bb: bb.irrigate_mm(Rule.REFILL, bb.planned_dose_mm(s.refill_fraction))),
                ])]),
            Action("hold: no need", lambda bb: bb.hold(Rule.NO_NEED)),
        ])

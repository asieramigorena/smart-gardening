"""
test_control.py
Behavior tree: the engine's composites, the rain skip, cycle and soak, and
one scenario per rule of the irrigation controller.

    .venv/bin/python -m unittest discover -s ML/tests -k Control

Written by Diego Revilla on 27-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

import math
import sys
import unittest
from datetime import date
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from control import (Action, Condition, ControllerSettings, Dosing, IrrigationController, Observation,  # noqa: E402
                     Quantiles, Rule, Selector, Sequence, Status)
from garden import (PLANTS, SOILS, GeoPoint, IrrigationMethod, IrrigationSystem, Planting, ProbeArray,  # noqa: E402
                    SoilProbe, ValidationError, Zone, ZoneRole)

NOON = pd.Timestamp("2026-06-15 12:00", tz="UTC")


def lettuce_bed(method: IrrigationMethod = IrrigationMethod.MICRO_SPRINKLER, flow_l_h: float = 30.0) -> Zone:
    """Like the Bilbao lettuce bed: loam takes 12 mm/h, 30 L/h on 1.2 m² delivers 25 mm/h."""
    return Zone(key="lettuce", name="lettuce", role=ZoneRole.DEPLOYMENT, area_m2=1.2,
                location=GeoPoint(latitude=43.26, longitude=-2.93), timezone="Europe/Madrid",
                soil=SOILS["loam"], planting=Planting(plant=PLANTS["lettuce"], sown_on=date(2026, 4, 20)),
                probes=ProbeArray([SoilProbe(depth_cm=10, channel="t10"), SoilProbe(depth_cm=30, channel="t30")]),
                irrigation=IrrigationSystem(method=method, flow_l_h=flow_l_h))


def readme_valve_s(zone: Zone, theta: float, root_depth_m: float, refill_fraction: float = 1.0) -> float:
    """t = λ·1000·(θ_FC − θ)·Z_r·A / (E_a·Q) hours (ML/docs/README.md), in seconds."""
    deficit_mm = 1000.0 * max(zone.soil.theta_fc - theta, 0.0) * root_depth_m
    return 3600.0 * refill_fraction * deficit_mm * zone.area_m2 / (zone.irrigation.application_efficiency * zone.irrigation.flow_l_h)


class Recorder:
    """Blackboard stand-in that records which leaves ran."""

    def __init__(self):
        self.trace, self.ran = [], []

    def leaf(self, name: str, ok: bool):
        def predicate(bb):
            bb.ran.append(name)
            return ok
        return Condition(name, predicate)


class TreeEngineTest(unittest.TestCase):
    def test_sequence_stops_at_the_first_failure(self):
        bb = Recorder()
        tree = Sequence("s", [bb.leaf("a", True), bb.leaf("b", False), bb.leaf("c", True)])
        self.assertIs(tree.tick(bb), Status.FAILURE)
        self.assertEqual(bb.ran, ["a", "b"])

    def test_sequence_succeeds_when_all_children_do(self):
        bb = Recorder()
        self.assertIs(Sequence("s", [bb.leaf("a", True), bb.leaf("b", True)]).tick(bb), Status.SUCCESS)
        self.assertEqual(bb.ran, ["a", "b"])

    def test_selector_stops_at_the_first_success(self):
        bb = Recorder()
        tree = Selector("f", [bb.leaf("a", False), bb.leaf("b", True), bb.leaf("c", True)])
        self.assertIs(tree.tick(bb), Status.SUCCESS)
        self.assertEqual(bb.ran, ["a", "b"])

    def test_selector_fails_when_all_children_do(self):
        bb = Recorder()
        self.assertIs(Selector("f", [bb.leaf("a", False), bb.leaf("b", False)]).tick(bb), Status.FAILURE)
        self.assertEqual(bb.ran, ["a", "b"])

    def test_guarded_action_and_trace(self):
        bb, effects = Recorder(), []
        tree = Selector("root", [Sequence("guarded", [bb.leaf("guard", False), Action("act", lambda _: effects.append(1))]),
                                 Action("fallback", lambda _: effects.append(2))])
        tree.tick(bb)
        self.assertEqual(effects, [2])
        self.assertEqual([name for name, _ in bb.trace], ["guard", "guarded", "fallback", "root"])

    def test_composite_needs_children(self):
        with self.assertRaises(ValueError):
            Sequence("empty", [])


class RainCoverTest(unittest.TestCase):
    def test_weighted_by_probability(self):
        self.assertTrue(Dosing.rain_covers(10.0, 100.0, 10.0, 0.8))
        self.assertTrue(Dosing.rain_covers(10.0, 80.0, 10.0, 0.8))      # 8 mm expected ≥ 0.8 × 10
        self.assertFalse(Dosing.rain_covers(10.0, 50.0, 10.0, 0.8))     # 5 mm expected
        self.assertFalse(Dosing.rain_covers(0.0, 100.0, 5.0, 0.8))

    def test_without_probability_trusts_the_amount(self):
        self.assertTrue(Dosing.rain_covers(8.0, None, 10.0, 0.8))
        self.assertFalse(Dosing.rain_covers(7.9, None, 10.0, 0.8))

    def test_nothing_to_cover(self):
        self.assertTrue(Dosing.rain_covers(0.0, None, 0.0, 0.8))


class PulsesTest(unittest.TestCase):
    def setUp(self):
        self.zone, self.soak = lettuce_bed(), 45 * 60.0
        # R = 25 mm/h, I = 12 mm/h → t_max = 12 · 0.75 / 13 h ≈ 41.5 min
        self.t_max = 3600.0 * 12.0 * 0.75 / 13.0

    def test_nothing_to_do(self):
        self.assertEqual(Dosing.pulses(0.0, self.zone, self.soak), ())

    def test_single_pulse_when_the_soil_keeps_up(self):
        drip = lettuce_bed(IrrigationMethod.DRIP, flow_l_h=6.0)          # 5 mm/h on loam
        pulses = Dosing.pulses(5000.0, drip, self.soak)
        self.assertEqual(len(pulses), 1)
        self.assertEqual((pulses[0].start_s, pulses[0].duration_s), (0.0, 5000.0))

    def test_cycle_and_soak(self):
        total = 2.5 * self.t_max
        pulses = Dosing.pulses(total, self.zone, self.soak)
        self.assertEqual(len(pulses), 3)
        self.assertAlmostEqual(sum(p.duration_s for p in pulses), total)
        self.assertTrue(all(p.duration_s <= self.t_max + 1e-6 for p in pulses))
        self.assertAlmostEqual(pulses[0].duration_s, pulses[-1].duration_s)
        self.assertEqual(pulses[0].start_s, 0.0)
        for a, b in zip(pulses, pulses[1:]):
            self.assertAlmostEqual(b.start_s, a.start_s + a.duration_s + self.soak)

    def test_short_run_is_one_pulse(self):
        self.assertEqual(len(Dosing.pulses(0.5 * self.t_max, self.zone, self.soak)), 1)

    def test_commands_fit_the_device_contract(self):
        pulses = Dosing.pulses(3200.4, self.zone, self.soak)        # 2 pulses of 1600 s
        commands = Dosing.commands(pulses)
        self.assertTrue(all(1 <= c.duration_s <= 900 and c.duration_s == int(c.duration_s) for c in commands))
        self.assertEqual(sum(c.duration_s for c in commands), round(pulses[0].duration_s) * 2)
        self.assertEqual(commands[1].start_s, commands[0].start_s + 900)   # pieces of one pulse run back to back
        self.assertEqual(commands[2].start_s, round(pulses[1].start_s))


class ScenarioBase(unittest.TestCase):
    def setUp(self):
        self.zone = lettuce_bed()
        self.ctl = IrrigationController(self.zone)
        bb = self.ctl.blackboard(Observation(time=NOON, theta_rz=0.2))
        self.refill, self.root = bb.theta_refill, bb.root_depth_m
        self.ok = {"10cm": 0, "30cm": 0}

    def observe(self, theta, q10=None, **kw) -> Observation:
        predictions = {} if q10 is None else {6: Quantiles(q10=q10, q50=q10 + 0.01),
                                              24: Quantiles(q10=q10, q50=q10 + 0.01)}
        return Observation(time=NOON, theta_rz=theta, probe_flags=kw.pop("flags", self.ok),
                           predictions=predictions, **kw)


class ControllerScenarioTest(ScenarioBase):
    def test_hold_when_the_forecast_stays_in_band(self):
        d = self.ctl.decide(self.observe(self.refill + 0.02, q10=self.refill + 0.005))
        self.assertEqual((d.rule, d.valve_s, d.pulses), (Rule.NO_NEED, 0.0, ()))

    def test_refill_when_the_10th_percentile_drops_below_refill(self):
        theta = self.refill - 0.02             # 53 min of sprinkler: more than one pulse can soak in
        d = self.ctl.decide(self.observe(theta, q10=self.refill - 0.03))
        self.assertEqual(d.rule, Rule.REFILL)
        expected = readme_valve_s(self.zone, theta, self.root, refill_fraction=0.8)
        self.assertAlmostEqual(d.valve_s, expected)
        self.assertAlmostEqual(sum(p.duration_s for p in d.pulses), d.valve_s)
        self.assertGreater(len(d.pulses), 1)                             # micro-sprinkler on loam
        self.assertAlmostEqual(d.litres, d.valve_s / 3600 * 30.0)

    def test_wait_for_rain_that_covers_the_dose(self):
        d = self.ctl.decide(self.observe(self.refill + 0.005, q10=self.refill - 0.01,
                                         rain_next_24h_mm=30.0, rain_prob_max_24h=90.0))
        self.assertEqual((d.rule, d.valve_s), (Rule.RAIN_EXPECTED, 0.0))

    def test_emergency_ignores_the_rain_forecast(self):
        theta = self.zone.soil.theta_wp + 0.03
        d = self.ctl.decide(self.observe(theta, q10=theta, rain_next_24h_mm=50.0, rain_prob_max_24h=100.0))
        self.assertEqual(d.rule, Rule.EMERGENCY)
        self.assertAlmostEqual(d.valve_s, min(readme_valve_s(self.zone, theta, self.root), 4 * 3600.0))

    def test_hold_while_the_last_dose_soaks_in(self):
        d = self.ctl.decide(self.observe(self.refill - 0.02, q10=self.refill - 0.03, hours_since_irrigation=2.0))
        self.assertEqual(d.rule, Rule.RECENTLY_IRRIGATED)

    def test_hold_at_field_capacity(self):
        d = self.ctl.decide(self.observe(self.zone.soil.theta_fc + 0.01, q10=self.refill - 0.01))
        self.assertEqual(d.rule, Rule.AT_FIELD_CAPACITY)

    def test_without_forecasts_it_acts_on_the_current_reading(self):
        self.assertEqual(self.ctl.decide(self.observe(self.refill - 0.01)).rule, Rule.REFILL)
        self.assertEqual(self.ctl.decide(self.observe(self.refill + 0.01)).rule, Rule.NO_NEED)

    def test_forecasts_beyond_the_lookahead_are_ignored(self):
        obs = Observation(time=NOON, theta_rz=self.refill + 0.02, probe_flags=self.ok,
                          predictions={48: Quantiles(q10=self.refill - 0.05, q50=self.refill)})
        self.assertEqual(self.ctl.decide(obs).rule, Rule.NO_NEED)


class FailsafeTest(ScenarioBase):
    def test_no_root_zone_value(self):
        d = self.ctl.decide(Observation(time=NOON, theta_rz=None, hours_since_good_reading=3))
        self.assertEqual((d.rule, d.valve_s), (Rule.SENSOR_FAULT, 0.0))

    def test_most_probes_flagged(self):
        d = self.ctl.decide(self.observe(self.refill - 0.05, flags={"10cm": 4, "30cm": 1}))
        self.assertEqual(d.rule, Rule.SENSOR_FAULT)

    def test_rise_without_water_is_a_fault(self):
        d = self.ctl.decide(self.observe(self.refill - 0.02, theta_rz_change_1h=0.05, rain_last_1h_mm=0.0))
        self.assertEqual(d.rule, Rule.SENSOR_FAULT)
        rained = self.ctl.decide(self.observe(self.refill - 0.02, theta_rz_change_1h=0.05, rain_last_1h_mm=6.0))
        self.assertEqual(rained.rule, Rule.REFILL)

    def test_blind_dose_after_a_long_outage(self):
        bb = self.ctl.blackboard(Observation(time=NOON, theta_rz=0.2))
        dry = Observation(time=NOON, theta_rz=None, hours_since_good_reading=72, blind_deficit_mm=bb.raw_mm + 5)
        d = self.ctl.decide(dry)
        self.assertEqual(d.rule, Rule.BLIND_DOSE)
        self.assertAlmostEqual(d.valve_s, Dosing.seconds_for_depth(self.zone, 0.5 * (bb.raw_mm + 5)))
        short = Observation(time=NOON, theta_rz=None, hours_since_good_reading=12, blind_deficit_mm=bb.raw_mm + 5)
        self.assertEqual(self.ctl.decide(short).rule, Rule.SENSOR_FAULT)
        # the interval rule sits below the fault branch, so blind doses must space themselves
        again = Observation(time=NOON, theta_rz=None, hours_since_good_reading=74, hours_since_irrigation=2,
                            blind_deficit_mm=bb.raw_mm + 5)
        self.assertEqual(self.ctl.decide(again).rule, Rule.SENSOR_FAULT)

    def test_trace_records_the_path(self):
        d = self.ctl.decide(self.observe(self.refill - 0.01, q10=self.refill - 0.02))
        self.assertIn(("refill λ", "success"), d.trace)
        self.assertEqual(d.trace[-1], ("irrigation", "success"))


class FrostGuardTest(ScenarioBase):
    def dry(self, air_temp_c, **kw) -> Observation:
        return self.observe(self.refill - 0.02, q10=self.refill - 0.03, air_temp_c=air_temp_c, **kw)

    def test_holds_near_freezing_even_when_dry(self):
        d = self.ctl.decide(self.dry(1.0))
        self.assertEqual((d.rule, d.valve_s, d.pulses), (Rule.FROST_GUARD, 0.0, ()))

    def test_threshold_is_inclusive(self):
        self.assertEqual(self.ctl.decide(self.dry(2.0)).rule, Rule.FROST_GUARD)

    def test_waters_above_the_guard(self):
        self.assertEqual(self.ctl.decide(self.dry(2.5)).rule, Rule.REFILL)

    def test_missing_temperature_is_not_frost(self):
        self.assertEqual(self.ctl.decide(self.dry(None)).rule, Rule.REFILL)

    def test_blocks_the_blind_dose(self):
        bb = self.ctl.blackboard(Observation(time=NOON, theta_rz=0.2))
        outage = Observation(time=NOON, theta_rz=None, hours_since_good_reading=72, blind_deficit_mm=bb.raw_mm + 5,
                             air_temp_c=0.5)
        self.assertEqual(self.ctl.decide(outage).rule, Rule.FROST_GUARD)

    def test_is_the_first_rule(self):
        trace = self.ctl.decide(self.dry(1.0)).trace
        self.assertEqual(trace[0], ("air ≤ 2 °C", "success"))
        self.assertEqual(trace[-2:], (("frost guard", "success"), ("irrigation", "success")))

    def test_threshold_comes_from_the_settings(self):
        ctl = IrrigationController(self.zone, ControllerSettings(frost_guard_c=5.0))
        self.assertEqual(ctl.decide(self.dry(4.0)).rule, Rule.FROST_GUARD)


class ControllerSetupTest(unittest.TestCase):
    def test_validation(self):
        training_zone = Zone(key="t", name="t", role=ZoneRole.TRAINING, area_m2=1.0,
                             location=GeoPoint(latitude=0, longitude=0), timezone="UTC", soil=SOILS["loam"],
                             planting=Planting(plant=PLANTS["turfgrass_cool"], season_start=(3, 1)),
                             probes=ProbeArray([SoilProbe(depth_cm=10, channel="p")]))
        with self.assertRaises(ValidationError):
            IrrigationController(training_zone)
        with self.assertRaises(ValidationError):
            ControllerSettings(refill_fraction=1.5)
        with self.assertRaises(ValidationError):
            Observation(time=pd.Timestamp("2026-06-15 12:00"), theta_rz=0.2)
        with self.assertRaises(ValidationError):
            Observation(time=NOON, theta_rz=0.2, rain_prob_max_24h=150)
        self.assertTrue(math.isinf(Observation(time=NOON, theta_rz=0.2).hours_since_irrigation))


if __name__ == "__main__":
    unittest.main()

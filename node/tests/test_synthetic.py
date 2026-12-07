import unittest
from datetime import datetime, timedelta, timezone

from gardening_node import contract
from gardening_node.synthetic import (DECIDE_OFFSET_MIN, HISTORY_HOURS, SCENARIO, SWEEPS, MlCalibration, ScenarioPlan,
                                      SyntheticNode, SyntheticPlan)

NOW = datetime(2026, 12, 7, 10, 37, 12, tzinfo=timezone.utc)


class SyntheticPlanTest(unittest.TestCase):
    def setUp(self):
        self.plan = SyntheticPlan(6, now=NOW)
        self.levels = self.plan.levels()

    def test_sweeps_cover_each_range_end_to_end(self):
        for field, (low, high) in SWEEPS.items():
            self.assertEqual(self.levels[0].values[field], low)
            self.assertEqual(self.levels[-1].values[field], high)

    def test_raw_is_an_integer_and_the_soil_dries(self):
        raws = [lv.values["soil_moisture_raw"] for lv in self.levels]
        self.assertTrue(all(isinstance(r, int) for r in raws))
        self.assertEqual(raws, sorted(raws, reverse=True))

    def test_whole_sweep_is_in_the_past_and_hour_aligned(self):
        self.assertEqual(self.levels[-1].hour_end, datetime(2026, 12, 7, 10, tzinfo=timezone.utc))
        for level in self.levels:
            self.assertEqual(level.hour_end.minute, 0)
            self.assertLessEqual(max(level.times), NOW)

    def test_readings_of_a_level_share_one_hourly_bin_before_decide_at(self):
        for level in self.levels:
            for t in level.times:
                self.assertTrue(level.hour_end - timedelta(hours=1) < t <= level.decide_at)
            self.assertEqual(level.hour_end - level.decide_at, timedelta(minutes=DECIDE_OFFSET_MIN))

    def test_needs_two_levels(self):
        with self.assertRaises(ValueError):
            SyntheticPlan(1, now=NOW)


class SyntheticNodeTest(unittest.TestCase):
    def setUp(self):
        self.node = SyntheticNode("pi-01", "bed-1", 0, 4095, 0.96, contract.load_validators())
        self.manifest = self.node.manifest(SyntheticPlan(3, now=NOW), "run")

    def test_every_payload_is_valid_and_carries_the_level_values(self):
        for level in self.manifest["levels"]:
            self.assertEqual(len(level["readings"]), 4)
            for reading in level["readings"]:
                self.assertEqual(reading["device_id"], "pi-01")
                for field, value in level["values"].items():
                    self.assertEqual(reading[field], value)

    def test_soil_moisture_uses_the_node_conversion(self):
        top = self.manifest["levels"][0]["readings"][0]
        self.assertEqual(top["soil_moisture"], 0.96)  # raw 4095 = VWC 1 x 0.96 m3

    def test_manifest_records_the_node_soil_settings(self):
        self.assertEqual(self.manifest["node"], {"soil_raw_dry": 0, "soil_raw_wet": 4095, "soil_bed_volume_m3": 0.96,
                                                 "soil_theta_dry": 0.0, "soil_theta_wet": 1.0})



class ScenarioPlanTest(unittest.TestCase):
    def setUp(self):
        self.calibration = MlCalibration.parse("0,100,0.05,0.25")
        self.levels = ScenarioPlan(self.calibration, now=NOW).levels()

    def test_covers_every_phase_hour_by_hour_up_to_the_last_full_hour(self):
        self.assertEqual(len(self.levels), sum(p.hours for p in SCENARIO))
        self.assertEqual(self.levels[-1].hour_end, datetime(2026, 12, 7, 10, tzinfo=timezone.utc))
        self.assertEqual([lv.phase for lv in self.levels if lv.index == 0 or lv.phase != self.levels[lv.index - 1].phase],
                         [p.name for p in SCENARIO])

    def test_decides_only_after_the_history(self):
        decided = [lv for lv in self.levels if lv.decide]
        self.assertEqual(len(decided), len(self.levels) - HISTORY_HOURS)
        self.assertGreaterEqual(NOW - decided[0].decide_at, timedelta(hours=71))
        self.assertLessEqual(NOW - decided[0].decide_at, timedelta(hours=72))

    def test_raw_follows_the_ml_calibration_within_the_noise(self):
        for level in self.levels:
            for _, values in level.samples:
                if level.theta is None:
                    self.assertIsNone(values["soil_moisture_raw"])
                else:
                    self.assertLessEqual(abs(values["soil_moisture_raw"] - self.calibration.raw(level.theta)), 1)

    def test_every_watered_phase_opens_the_valve_before_its_first_reading(self):
        watered = [lv for lv in self.levels if lv.openings]
        self.assertEqual(len(watered), sum(p.watered for p in SCENARIO))
        for level in watered:
            self.assertLess(min(start for start, _ in level.openings), level.times[0])

    def test_frost_night_is_at_or_below_the_frost_guard_and_hot_day_is_hot(self):
        frost = [v["air_temp"] for lv in self.levels if lv.phase == "frost night" for _, v in lv.samples]
        hot = [v["air_temp"] for lv in self.levels if lv.phase == "hot day" for _, v in lv.samples]
        self.assertLessEqual(max(frost), 2.0)
        self.assertGreaterEqual(max(hot), 35.0)

    def test_no_dry_hour_rises_faster_than_the_ml_tolerates(self):
        thetas = [(lv.theta, bool(lv.openings)) for lv in self.levels]
        for (before, _), (after, watered) in zip(thetas, thetas[1:]):
            if before is not None and after is not None and not watered:
                self.assertLessEqual(after - before, 0.02)

    def test_manifest_messages_are_valid(self):
        node = SyntheticNode("pi-01", "bed-1", 0, 4095, 0.96, contract.load_validators())
        manifest = node.manifest(ScenarioPlan(self.calibration, now=NOW), "run", {"ml_calibration": {}})
        events = [e for lv in manifest["levels"] for e in lv["events"]]
        self.assertEqual(len(events), 4 * sum(p.watered for p in SCENARIO))
        self.assertEqual(manifest["plan"], "scenario")


if __name__ == "__main__":
    unittest.main()

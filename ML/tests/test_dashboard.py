"""
test_dashboard.py
The bucket forecaster shared by the season replay and the dashboard, and the
dashboard's inference engine (the latter only when data/dashboard/app is built).

    .venv/bin/python -m unittest discover -s ML/tests -k Forecaster -k Inference

Written by Diego Revilla on 28-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path

ML = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ML / "src"))
sys.path.insert(0, str(ML / "dashboard"))

from control import BucketForecaster  # noqa: E402
from garden import SOILS, ValidationError  # noqa: E402

DATA = ML.parent / "data" / "dashboard" / "app"


class BucketForecasterTest(unittest.TestCase):
    def setUp(self):
        self.soil = SOILS["loam"]          # θ_FC 0.25, θ_WP 0.12
        self.f = BucketForecaster(self.soil, {6: -0.004, 24: -0.01})

    def test_drying_and_offsets(self):
        p = self.f.predict(0.20, kc=1.0, root_depth_m=0.5, fc_rain={6: 0.0, 24: 0.0}, fc_et0={6: 1.0, 24: 5.0})
        self.assertAlmostEqual(p[24].q50, 0.20 - 5.0 / 500.0)
        self.assertAlmostEqual(p[24].q10, p[24].q50 - 0.01)
        self.assertGreater(p[6].q50, p[24].q50)

    def test_rain_above_field_capacity_drains(self):
        p = self.f.predict(0.24, kc=1.0, root_depth_m=0.5, fc_rain={6: 30.0, 24: 30.0}, fc_et0={6: 0.0, 24: 0.0})
        self.assertLess(p[24].q50, 0.24 + 30.0 / 500.0)
        self.assertGreater(p[24].q50, self.soil.theta_fc)
        self.assertGreater(p[6].q50, p[24].q50)           # more time to drain at 24 h

    def test_never_below_wilting_point_and_skips_missing_windows(self):
        p = self.f.predict(0.13, kc=1.2, root_depth_m=0.2, fc_rain={6: 0.0, 24: math.nan}, fc_et0={6: 20.0})
        self.assertEqual(set(p), {6})
        self.assertEqual(p[6].q50, self.soil.theta_wp)

    def test_offsets_must_not_be_positive(self):
        with self.assertRaises(ValidationError):
            BucketForecaster(self.soil, {6: 0.01})


@unittest.skipUnless((DATA / "series_darrington.json").exists(), "dashboard data not built")
class InferenceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from inference import InferenceEngine, InferenceError
        cls.engine, cls.Error = InferenceEngine(DATA), InferenceError

    def test_options_list_sites_beds_and_settings(self):
        o = self.engine.options()
        self.assertIn("darrington", o["sites"])
        self.assertIn("refill_fraction", o["settings"])
        self.assertTrue(o["sites"]["darrington"]["beds"]["darrington"]["hypothetical_valve"])

    def test_decision_and_path_are_consistent(self):
        r = self.engine.infer({"site": "darrington", "time": "2025-07-20T12:00"})
        self.assertEqual(r["decision"]["rule"], "emergency")          # unirrigated grassland in July
        lit = [name for name, status in r["decision"]["trace"] if status == "success"]
        self.assertIn("full refill", lit)
        self.assertTrue(all(1 <= c["duration_s"] <= 900 for c in r["decision"]["commands"]))
        self.assertEqual(set(r["predictions"]), {"6", "24", "48"})

    def test_what_ifs(self):
        q = {"site": "darrington", "time": "2025-07-20T12:00"}
        self.assertEqual(self.engine.infer({**q, "fault": "1", "outage_hours": "12"})["decision"]["rule"], "sensor fault")
        self.assertEqual(self.engine.infer({**q, "fault": "1", "outage_hours": "72"})["decision"]["rule"], "blind dose")
        self.assertEqual(self.engine.infer({**q, "hours_since_irrigation": "2"})["decision"]["rule"], "recently irrigated")
        wet = self.engine.infer({**q, "theta": "0.3"})
        self.assertEqual(wet["decision"]["rule"], "at field capacity")
        self.assertTrue(wet["observation"]["theta_overridden"])

    def test_settings_change_the_dose(self):
        q = {"site": "darrington", "time": "2025-06-01T12:00", "theta": "0.15", "lookahead_h": "48"}
        small = self.engine.infer({**q, "refill_fraction": "0.5"})["decision"]
        large = self.engine.infer({**q, "refill_fraction": "1.0"})["decision"]
        if small["rule"] == "refill" and large["rule"] == "refill":
            self.assertLess(small["valve_s"], large["valve_s"])

    def test_bad_requests(self):
        for q in ({"site": "mars"}, {"site": "darrington", "refill_fraction": "3"},
                  {"site": "bilbao", "bed": "darrington"}, {"site": "darrington", "time": "yesterday-ish"}):
            with self.assertRaises(self.Error):
                self.engine.infer(q)


if __name__ == "__main__":
    unittest.main()

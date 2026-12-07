"""
test_check_calibration.py
Tests of the calibration checker without the stack (no database, no API).

Written by Diego Revilla on 07-12-2026
Copyright University of Deusto
"""

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from check_calibration import Agreement, Fit, LevelResult, Manifest, Transport  # noqa: E402

NODE = {"soil_raw_dry": 0, "soil_raw_wet": 4095, "soil_bed_volume_m3": 0.96}
TS = "2026-12-07T09:05:00Z"
AT = datetime(2026, 12, 7, 9, 5, tzinfo=timezone.utc)


def reading(**fields):
    return {"ts": TS, "soil_moisture_raw": 2048, "soil_moisture": 0.4801, "air_temp": 12.5, "air_humidity": 50.0,
            "light": 30.0, **fields}


class ManifestTest(unittest.TestCase):
    def setUp(self):
        self.manifest = Manifest("run", "pi-01", "bed-1", NODE, [{"readings": [reading()]}])

    def test_node_theta_is_the_bed_water_over_the_soil_volume(self):
        self.assertAlmostEqual(self.manifest.node_theta(reading()), 0.4801 / 0.96)

    def test_node_theta_of_an_older_node_comes_from_the_raw_count(self):
        old = reading(soil_moisture=None)
        self.assertAlmostEqual(self.manifest.node_theta(old), 2048 / 4095)

    def test_node_theta_is_missing_when_the_probe_failed(self):
        self.assertIsNone(self.manifest.node_theta(reading(soil_moisture=None, soil_moisture_raw=None)))


class TransportTest(unittest.TestCase):
    def row(self, **fields):
        return {**reading(**fields), "ts": AT}

    def test_identical_values_pass(self):
        self.assertEqual(Transport().compare([reading()], [self.row()]), ([], []))

    def test_numeric_storage_noise_is_tolerated(self):
        self.assertEqual(Transport().compare([reading()], [self.row(air_temp=12.5000000001)]), ([], []))

    def test_changed_value_is_reported(self):
        missing, changed = Transport().compare([reading()], [self.row(light=3.0)])
        self.assertEqual([(m.field, m.sent, m.stored) for m in changed], [("light", 30.0, 3.0)])

    def test_null_must_stay_null(self):
        _, changed = Transport().compare([reading(air_temp=None)], [self.row(air_temp=0.0)])
        self.assertEqual([m.field for m in changed], ["air_temp"])

    def test_missing_reading_is_reported(self):
        self.assertEqual(Transport().compare([reading()], []), ([TS], []))


class LevelResultTest(unittest.TestCase):
    def test_theta_error_is_ml_minus_node(self):
        result = LevelResult(0, TS, 2048, 0.5, 10.0, ml_theta=0.3)
        self.assertAlmostEqual(result.theta_error, -0.2)

    def test_theta_error_needs_both(self):
        self.assertIsNone(LevelResult(0, TS, 2048, 0.5, 10.0).theta_error)


class CalibratedTest(unittest.TestCase):
    def test_within_every_tolerance(self):
        self.assertTrue(Agreement().calibrated(Fit(1.01, 0.005, 0.01, 10)))

    def test_scale_error_fails(self):
        self.assertFalse(Agreement().calibrated(Fit(0.5, 0.0, 0.25, 10)))


class AgreementTest(unittest.TestCase):
    def test_identical_series_fit_the_identity(self):
        fit = Agreement().fit([0.1, 0.2, 0.3], [0.1, 0.2, 0.3])
        self.assertAlmostEqual(fit.gain, 1.0)
        self.assertAlmostEqual(fit.offset, 0.0)
        self.assertAlmostEqual(fit.max_abs_error, 0.0)
        self.assertEqual(fit.points, 3)

    def test_scale_error_has_a_perfect_line_but_a_large_gap(self):
        fit = Agreement().fit([0.2, 0.4, 0.6], [0.1, 0.2, 0.3])
        self.assertAlmostEqual(fit.gain, 0.5)
        self.assertAlmostEqual(fit.offset, 0.0)
        self.assertAlmostEqual(fit.max_abs_error, 0.3)

    def test_offset_is_found(self):
        fit = Agreement().fit([0.1, 0.2, 0.3], [0.15, 0.25, 0.35])
        self.assertAlmostEqual(fit.gain, 1.0)
        self.assertAlmostEqual(fit.offset, 0.05)

    def test_levels_missing_either_value_are_skipped(self):
        fit = Agreement().fit([0.1, None, 0.3, 0.4], [0.1, 0.2, None, 0.4])
        self.assertEqual(fit.points, 2)

    def test_too_few_points_give_none(self):
        self.assertIsNone(Agreement().fit([0.1, None], [0.1, 0.2]))

    def test_constant_node_values_give_none(self):
        self.assertIsNone(Agreement().fit([0.2, 0.2, 0.2], [0.1, 0.2, 0.3]))


if __name__ == "__main__":
    unittest.main()

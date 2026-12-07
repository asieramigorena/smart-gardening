"""The node's readings message against the real docs/contracts schema."""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from jsonschema import Draft202012Validator

from gardening_node import contract, sensors

VALIDATOR = contract.readings_validator()
TAKEN_AT = datetime(2026, 11, 19, 10, 15, tzinfo=timezone.utc)


def _broken():
    raise OSError("I2C bus error")


def _reading_with(readers):
    with mock.patch.object(sensors, "READERS", readers):
        values = sensors.read_all()
    return contract.build_reading("pi-01", "bed-1", TAKEN_AT, values)


class ReadingMessageTest(unittest.TestCase):
    def test_reading_with_every_sensor_working_follows_the_contract(self):
        readers = dict(zip(sensors.READERS, [lambda: 2310, lambda: 72.4, lambda: (14.2, 63.0)]))
        body = _reading_with(readers)
        contract.encode(body, VALIDATOR)  # raises if it breaks the contract
        self.assertEqual(body["soil_moisture_raw"], 2310)

    def test_reading_with_every_sensor_failing_still_follows_the_contract(self):
        # Contract: a failed sensor is null, and soil_moisture_raw is always present
        body = _reading_with({fields: _broken for fields in sensors.READERS})
        contract.encode(body, VALIDATOR)
        self.assertIsNone(body["soil_moisture_raw"])

    def test_timestamp_is_utc_with_z_even_from_local_time(self):
        # 11:15 in Bilbao (UTC+1) is 10:15Z; offsets like +01:00 are rejected by the contract
        bilbao = timezone(timedelta(hours=1))
        body = contract.build_reading("pi-01", "bed-1", datetime(2026, 11, 19, 11, 15, tzinfo=bilbao), {})
        self.assertEqual(body["ts"], "2026-11-19T10:15:00Z")

    def test_message_breaking_the_contract_is_not_encoded(self):
        body = contract.build_reading("pi-01", "bed-1", TAKEN_AT, {"soil_moisture_raw": 2310, "light": 120})
        with self.assertRaises(contract.ContractError):
            contract.encode(body, VALIDATOR)

    def test_payload_over_8_kb_is_not_encoded(self):
        accept_anything = Draft202012Validator({})
        with self.assertRaises(contract.ContractError):
            contract.encode({"padding": "x" * 8192}, accept_anything)

    def test_missing_schema_is_a_clear_error(self):
        with tempfile.TemporaryDirectory() as empty:
            with self.assertRaises(contract.ContractError):
                contract.readings_validator(empty)

    def test_soil_moisture_is_omitted_without_calibration_bed_size_or_reading(self):
        calibrated = {"soil_raw_dry": 0, "soil_raw_wet": 2500}
        cases = (
            ({"soil_moisture_raw": 1500}, {"soil_bed_volume_m3": 0.4}),   # not calibrated
            ({"soil_moisture_raw": 1500}, calibrated),                     # bed size unknown
            ({"soil_moisture_raw": None}, {**calibrated, "soil_bed_volume_m3": 0.4}),  # sensor failed
        )
        for values, settings in cases:
            with self.subTest(settings=settings):
                body = contract.build_reading("pi-01", "bed-1", TAKEN_AT, values, **settings)
                self.assertNotIn("soil_moisture", body)
                contract.encode(body, VALIDATOR)

    def test_soil_moisture_is_m3_of_water_in_the_bed(self):
        body = contract.build_reading(
            "pi-01", "bed-1", TAKEN_AT, {"soil_moisture_raw": 625},
            soil_raw_dry=0, soil_raw_wet=2500, soil_bed_volume_m3=0.4,
        )
        self.assertEqual(body["soil_moisture"], 0.1)  # 25 % of 0.4 m3
        contract.encode(body, VALIDATOR)

    def test_theta_points_give_theta_as_the_ml_calibration_does(self):
        # same map as ML/config/devices.toml: raw 0 -> 0.05, raw 100 -> 0.25, extrapolated beyond
        vwc = contract.volumetric_water_content
        self.assertAlmostEqual(vwc(50, 0, 100, 0.05, 0.25), 0.15)
        self.assertAlmostEqual(vwc(150, 0, 100, 0.05, 0.25), 0.35)
        self.assertEqual(vwc(4095, 0, 100, 0.05, 0.25), 1.0)
        body = contract.build_reading(
            "pi-01", "bed-1", TAKEN_AT, {"soil_moisture_raw": 50},
            soil_raw_dry=0, soil_raw_wet=100, soil_bed_volume_m3=0.4, soil_theta_dry=0.05, soil_theta_wet=0.25,
        )
        self.assertEqual(body["soil_moisture"], 0.06)  # 0.15 x 0.4 m3

    def test_a_large_terrain_can_hold_more_than_100_m3(self):
        body = contract.build_reading(
            "pi-01", "bed-1", TAKEN_AT, {"soil_moisture_raw": 2000},
            soil_raw_dry=0, soil_raw_wet=2500, soil_bed_volume_m3=500,
        )
        self.assertEqual(body["soil_moisture"], 400.0)
        contract.encode(body, VALIDATOR)

    def test_vwc_works_for_both_polarities_and_is_clamped(self):
        vwc = contract.volumetric_water_content
        self.assertEqual(vwc(2000, dry=3000, wet=1000), 0.5)  # value falls when wetter
        self.assertEqual(vwc(3500, dry=3000, wet=1000), 0.0)
        self.assertEqual(vwc(500, dry=3000, wet=1000), 1.0)
        self.assertEqual(vwc(1500, dry=1000, wet=3000), 0.25)

if __name__ == "__main__":
    unittest.main()

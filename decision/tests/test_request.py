"""Building the decision request from the store's rows."""

from __future__ import annotations

import unittest
from datetime import timedelta
from decimal import Decimal

from decision.contract import ContractError
from decision.request import build_request

from .helpers import CONTRACT, DECIDE_AT, reading


def build(readings, openings=()):
    return build_request("bed-1", "pi-01", DECIDE_AT, readings, list(openings))


class BuildRequestTest(unittest.TestCase):
    def test_full_request_passes_the_contract(self):
        readings = [reading(DECIDE_AT - timedelta(minutes=5 * i), 2000 + i, air_temp=Decimal("9.5"),
                            air_humidity=Decimal("81"), light=Decimal("35.0"), soil_moisture=Decimal("0.4"))
                    for i in range(864)]  # 72 h of 5-minute readings
        openings = [{"started_at": DECIDE_AT - timedelta(hours=20), "duration_s": 900}]
        request = build(readings, openings)
        CONTRACT.check_request(request)
        self.assertEqual(request["schema_version"], 1)
        self.assertEqual((request["zone"], request["device_id"]), ("bed-1", "pi-01"))
        self.assertEqual(request["decide_at"], "2026-11-19T10:30:00Z")
        self.assertEqual(len(request["readings"]), 864)
        newest = request["readings"][-1]
        self.assertEqual(newest, {"ts": "2026-11-19T10:30:00Z", "soil_moisture_raw": 2000, "soil_moisture": 0.4,
                                  "light": 35.0, "air_temp": 9.5, "air_humidity": 81.0})
        self.assertIsInstance(newest["air_temp"], float)

    def test_only_the_72_hours_before_decide_at(self):
        readings = [
            reading(DECIDE_AT - timedelta(hours=72)),               # oldest instant allowed
            reading(DECIDE_AT - timedelta(hours=72, seconds=1)),    # too old
            reading(DECIDE_AT + timedelta(seconds=1)),              # after decide_at (node clock ahead)
            reading(DECIDE_AT),
        ]
        request = build(readings)
        self.assertEqual([r["ts"] for r in request["readings"]], ["2026-11-16T10:30:00Z", "2026-11-19T10:30:00Z"])
        CONTRACT.check_request(request)

    def test_at_most_the_newest_1000_readings(self):
        readings = [reading(DECIDE_AT - timedelta(minutes=i)) for i in range(1500)]
        request = build(readings)
        self.assertEqual(len(request["readings"]), 1000)
        self.assertEqual(request["readings"][0]["ts"], "2026-11-18T17:51:00Z")   # 999 min before
        self.assertEqual(request["readings"][-1]["ts"], "2026-11-19T10:30:00Z")
        CONTRACT.check_request(request)

    def test_no_repeated_ts(self):
        ts = DECIDE_AT - timedelta(minutes=5)
        request = build([reading(ts, 100), reading(ts, 200), reading(DECIDE_AT)])
        self.assertEqual([r["ts"] for r in request["readings"]], ["2026-11-19T10:25:00Z", "2026-11-19T10:30:00Z"])
        CONTRACT.check_request(request)

    def test_readings_sorted_oldest_first_whatever_the_input_order(self):
        request = build([reading(DECIDE_AT), reading(DECIDE_AT - timedelta(hours=1))])
        self.assertEqual([r["ts"] for r in request["readings"]], ["2026-11-19T09:30:00Z", "2026-11-19T10:30:00Z"])

    def test_failed_sensors(self):
        request = build([reading(DECIDE_AT, None, air_temp=None, light=Decimal("12"))])
        # soil_moisture_raw is required and may be null; the optional sensors are left out.
        self.assertEqual(request["readings"], [{"ts": "2026-11-19T10:30:00Z", "soil_moisture_raw": None, "light": 12.0}])
        CONTRACT.check_request(request)

    def test_fractional_seconds_are_kept(self):
        request = build([reading(DECIDE_AT - timedelta(microseconds=250000))])
        self.assertEqual(request["readings"][0]["ts"], "2026-11-19T10:29:59.750000Z")
        CONTRACT.check_request(request)

    def test_no_readings_means_no_request(self):
        self.assertIsNone(build([]))
        self.assertIsNone(build([reading(DECIDE_AT - timedelta(hours=80))]))

    def test_valve_openings_from_the_events(self):
        openings = [
            {"started_at": DECIDE_AT - timedelta(hours=2), "duration_s": 300},     # finished early
            {"started_at": DECIDE_AT - timedelta(hours=30), "duration_s": 900},
            {"started_at": DECIDE_AT - timedelta(hours=73), "duration_s": 900},    # outside the window
        ]
        request = build([reading(DECIDE_AT)], openings)
        self.assertEqual(request["valve_openings"], [
            {"started_at": "2026-11-18T04:30:00Z", "duration_s": 900},
            {"started_at": "2026-11-19T08:30:00Z", "duration_s": 300},
        ])
        CONTRACT.check_request(request)

    def test_no_openings_is_an_empty_list(self):
        request = build([reading(DECIDE_AT)])
        self.assertEqual(request["valve_openings"], [])
        CONTRACT.check_request(request)


class RequestContractTest(unittest.TestCase):
    def test_duplicate_ts_is_refused(self):
        request = build([reading(DECIDE_AT)])
        request["readings"].append(dict(request["readings"][0]))
        with self.assertRaisesRegex(ContractError, "same ts"):
            CONTRACT.check_request(request)

    def test_reading_outside_the_window_is_refused(self):
        request = build([reading(DECIDE_AT)])
        request["readings"][0]["ts"] = "2026-11-19T10:31:00Z"
        with self.assertRaisesRegex(ContractError, "outside the 72 h"):
            CONTRACT.check_request(request)

    def test_schema_breach_is_refused(self):
        request = build([reading(DECIDE_AT)])
        request["readings"][0]["soil_moisture_raw"] = 5000
        with self.assertRaisesRegex(ContractError, "decision_request: readings/0/soil_moisture_raw"):
            CONTRACT.check_request(request)


if __name__ == "__main__":
    unittest.main()

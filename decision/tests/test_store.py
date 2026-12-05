"""Store: parameters, type conversion and connection handling, with a mocked psycopg connection."""

from __future__ import annotations

import unittest
from datetime import timedelta
from decimal import Decimal
from unittest import mock

import psycopg

from decision import store as store_module
from decision.store import Store, StoreError

from .helpers import DECIDE_AT


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.cursor = mock.MagicMock()
        self.cursor.description = [("col",)]
        self.conn = mock.MagicMock(closed=False)
        self.conn.cursor.return_value.__enter__.return_value = self.cursor
        self.connect = mock.Mock(return_value=self.conn)
        self.store = Store(self.connect)

    def test_devices_skip_the_e2e_test_zone(self):
        self.cursor.fetchall.return_value = [{"device_id": "pi-01", "zone_id": "bed-1"}]
        self.assertEqual(self.store.devices(), [{"device_id": "pi-01", "zone_id": "bed-1"}])
        sql = self.cursor.execute.call_args.args[0]
        self.assertIn("zone_id <> 'e2e-test'", sql)
        self.assertIn("zone_id IS NOT NULL", sql)

    def test_numeric_columns_become_floats(self):
        self.cursor.fetchall.return_value = [{"ts": DECIDE_AT, "soil_moisture_raw": 2000, "air_temp": Decimal("9.5")}]
        rows = self.store.readings("pi-01", "bed-1", DECIDE_AT - timedelta(hours=72), DECIDE_AT, 1000)
        self.assertEqual(rows, [{"ts": DECIDE_AT, "soil_moisture_raw": 2000, "air_temp": 9.5}])
        self.assertIsInstance(rows[0]["air_temp"], float)
        sql, params = self.cursor.execute.call_args.args
        self.assertIn("ORDER BY ts DESC", sql)
        self.assertEqual(params["limit"], 1000)
        self.assertEqual(params["device_id"], "pi-01")

    def test_command_events_by_type(self):
        self.cursor.fetchall.return_value = [
            {"type": "irrigation_started", "duration_s": 900, "reason": None},
            {"type": "irrigation_finished", "duration_s": 899, "reason": None},
        ]
        events = self.store.command_events("3f6c2a1e-8b4d-4c7a-9e21-5d0b7f9a1c34")
        self.assertEqual(events["irrigation_finished"]["duration_s"], 899)

    def test_running_irrigation_none(self):
        self.cursor.fetchall.return_value = []
        self.assertIsNone(self.store.running_irrigation("bed-1", DECIDE_AT))

    def test_lost_connection_is_reopened_on_the_next_call(self):
        self.cursor.execute.side_effect = [psycopg.OperationalError("server closed the connection"), None]
        self.cursor.fetchall.return_value = []
        with self.assertRaisesRegex(StoreError, "database unavailable"):
            self.store.devices()
        self.conn.close.assert_called_once()
        self.store.devices()
        self.assertEqual(self.connect.call_count, 2)

    def test_cannot_connect(self):
        self.connect.side_effect = psycopg.OperationalError("connection refused")
        with self.assertRaises(StoreError):
            self.store.devices()

    def test_refused_statement(self):
        self.cursor.execute.side_effect = psycopg.errors.CheckViolation("decisions_duration_s_check")
        with self.assertRaisesRegex(StoreError, "database error"):
            self.store.insert_decision({})
        self.conn.close.assert_not_called()

    def test_running_query_ignores_rejections(self):
        # A command_rejected for a command that started is a QoS 1 duplicate: the valve is still open.
        self.assertNotIn("command_rejected", store_module.SELECT_RUNNING)
        self.assertIn("irrigation_finished", store_module.SELECT_RUNNING)


if __name__ == "__main__":
    unittest.main()

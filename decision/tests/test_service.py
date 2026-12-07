"""One decision per node: what is read, sent, stored and started, with everything mocked."""

from __future__ import annotations

import unittest
import uuid
from datetime import timedelta
from typing import Any
from unittest import mock

from decision.api import DecisionApiError
from decision.service import DecisionService, decision_row
from decision.store import StoreError

from .helpers import CONTRACT, DECIDE_AT, FakeClock, hold_decision, irrigate_decision, reading


class FakeStore:
    def __init__(self):
        self.device_rows = [{"device_id": "pi-01", "zone_id": "bed-1"}]
        self.reading_rows = [reading(DECIDE_AT - timedelta(minutes=5)), reading(DECIDE_AT)]
        self.opening_rows: list[dict[str, Any]] = []
        self.running: dict[str, Any] | None = None
        self.inserted: list[dict[str, Any]] = []
        self.insert_error: StoreError | None = None
        self.calls: list[tuple] = []
        self.closed = False

    def devices(self):
        return self.device_rows

    def readings(self, *args):
        self.calls.append(("readings", *args))
        return self.reading_rows

    def openings(self, *args):
        self.calls.append(("openings", *args))
        return self.opening_rows

    def running_irrigation(self, zone, since):
        self.calls.append(("running_irrigation", zone, since))
        return self.running

    def insert_decision(self, row):
        if self.insert_error:
            raise self.insert_error
        self.inserted.append(row)
        return str(uuid.uuid4())

    def command_events(self, command_id):
        return {}

    def close(self):
        self.closed = True


class ServiceTestCase(unittest.TestCase):
    dry_run = False

    def setUp(self):
        self.clock = FakeClock()
        self.store = FakeStore()
        self.api = mock.Mock(url="http://decision-api:8080/v1/decisions")
        self.api.decide.return_value = hold_decision()
        self.publisher = mock.Mock()
        self.runners: list[mock.Mock] = []
        self.service = DecisionService(
            store=self.store, api=self.api, contract=CONTRACT, publisher=self.publisher, clock=self.clock,
            interval_s=3600, dry_run=self.dry_run, runner_factory=self.make_runner,
        )

    def make_runner(self, **kwargs):
        runner = mock.Mock(kwargs=kwargs, zone=kwargs["zone"])
        runner.is_alive.return_value = True
        self.runners.append(runner)
        return runner

    def sent_request(self) -> dict[str, Any]:
        return self.api.decide.call_args.args[0]


class DecisionTest(ServiceTestCase):
    def test_request_is_built_from_the_store_and_valid(self):
        self.store.opening_rows = [{"started_at": DECIDE_AT - timedelta(hours=10), "duration_s": 600}]
        self.assertEqual(self.service.decide("pi-01", "bed-1"), "hold")
        request = self.sent_request()
        CONTRACT.check_request(request)
        self.assertEqual(request["decide_at"], "2026-11-19T10:30:00Z")
        self.assertEqual(len(request["readings"]), 2)
        self.assertEqual(request["valve_openings"], [{"started_at": "2026-11-19T00:30:00Z", "duration_s": 600}])
        self.assertIn(("readings", "pi-01", "bed-1", DECIDE_AT - timedelta(hours=72), DECIDE_AT, 1000), self.store.calls)
        self.assertIn(("openings", "bed-1", DECIDE_AT - timedelta(hours=72), DECIDE_AT, 500), self.store.calls)

    def test_hold_is_stored(self):
        self.service.decide("pi-01", "bed-1")
        self.assertEqual(self.store.inserted, [{
            "zone_id": "bed-1",
            "decided_at": DECIDE_AT,
            "irrigate": False,
            "duration_s": None,
            "water_l": 0,
            "reason": "rain expected: The bed will need water within 24 h, but 12 mm of rain at 90 % probability "
                      "covers the dose: hold.",
            "model_version": "decision-1.0.0+bucket",
            "command_id": None,
        }])
        self.assertIn("rain", self.store.inserted[0]["reason"])
        self.assertEqual(self.runners, [])

    def test_irrigate_is_stored_and_its_schedule_started(self):
        self.api.decide.return_value = irrigate_decision()
        self.assertEqual(self.service.decide("pi-01", "bed-1"), "irrigate")
        row = self.store.inserted[0]
        self.assertTrue(row["irrigate"])
        self.assertEqual(row["duration_s"], 2400)          # valve_s, the whole schedule
        self.assertEqual(row["water_l"], 16.0)
        self.assertTrue(row["reason"].startswith("refill: "))
        uuid.UUID(row["command_id"])
        (runner,) = self.runners
        self.assertEqual(runner.kwargs["first_command_id"], row["command_id"])
        self.assertEqual(runner.kwargs["device_id"], "pi-01")
        self.assertIs(runner.kwargs["publisher"], self.publisher)
        runner.start.assert_called_once()

    def test_decision_row_with_irrigate_false(self):
        row = decision_row(hold_decision(), "ignored")
        self.assertFalse(row["irrigate"])
        self.assertIsNone(row["duration_s"])
        self.assertIsNone(row["command_id"])

    def test_no_readings_does_not_call_the_api(self):
        self.store.reading_rows = []
        self.assertEqual(self.service.decide("pi-01", "bed-1"), "no_readings")
        self.api.decide.assert_not_called()
        self.assertEqual(self.store.inserted, [])

    def test_api_errors_never_irrigate(self):
        errors = [
            DecisionApiError("decision API answered 400", status=400, transient=False,
                             problem={"title": "Request breaks the schema", "detail": "(body): ..."}),
            DecisionApiError("decision API answered 422", status=422, transient=False, problem={"title": "x"}),
            DecisionApiError("decision API answered 500", status=500, transient=True, problem="boom"),
            DecisionApiError("decision API unreachable: timed out", transient=True),
        ]
        for error in errors:
            self.api.decide.side_effect = error
            self.assertEqual(self.service.decide("pi-01", "bed-1"), "api_error")
        self.assertEqual(self.store.inserted, [])
        self.assertEqual(self.runners, [])

    def test_invalid_answer_never_irrigates(self):
        decision = irrigate_decision()
        decision["valve_s"] = 1          # does not add up
        self.api.decide.return_value = decision
        self.assertEqual(self.service.decide("pi-01", "bed-1"), "api_error")
        self.assertEqual(self.store.inserted, [])
        self.assertEqual(self.runners, [])

    def test_decision_not_stored_means_no_irrigation(self):
        self.api.decide.return_value = irrigate_decision()
        self.store.insert_error = StoreError("database unavailable")
        self.assertEqual(self.service.decide("pi-01", "bed-1"), "error")
        self.assertEqual(self.runners, [])

    def test_zone_with_irrigation_in_progress_is_skipped(self):
        self.store.running = {"command_id": str(uuid.uuid4()), "device_id": "pi-01",
                              "started_at": DECIDE_AT - timedelta(minutes=3), "duration_s": 900}
        self.assertEqual(self.service.decide("pi-01", "bed-1"), "skipped")
        self.api.decide.assert_not_called()
        # An irrigation_started counts as running for VALVE_MAX_S (900 s) + 5 min.
        self.assertIn(("running_irrigation", "bed-1", DECIDE_AT - timedelta(seconds=1200)), self.store.calls)

    def test_zone_with_a_schedule_still_running_is_skipped(self):
        self.api.decide.return_value = irrigate_decision()
        self.service.decide("pi-01", "bed-1")
        self.assertEqual(self.service.decide("pi-01", "bed-1"), "skipped")
        self.assertEqual(self.api.decide.call_count, 1)
        self.runners[0].is_alive.return_value = False      # finished: decide again
        self.service.decide("pi-01", "bed-1")
        self.assertEqual(self.api.decide.call_count, 2)


class CycleTest(ServiceTestCase):
    def test_every_device_except_the_e2e_test_zone(self):
        self.store.device_rows = [{"device_id": "pi-01", "zone_id": "bed-1"},
                                  {"device_id": "e2e-check", "zone_id": "e2e-test"}]
        counts = self.service.run_cycle()
        self.assertEqual(counts, {"hold": 1})
        self.assertEqual([c.args[0]["device_id"] for c in self.api.decide.call_args_list], ["pi-01"])

    def test_database_down_skips_the_cycle(self):
        self.store.devices = mock.Mock(side_effect=StoreError("database unavailable"))
        self.assertEqual(self.service.run_cycle(), {})
        self.api.decide.assert_not_called()

    def test_once_runs_one_cycle_and_closes(self):
        self.service.run(once=True)
        self.api.decide.assert_called_once()
        self.assertTrue(self.store.closed)

    def test_stop_before_the_loop(self):
        self.clock.stop.set()
        self.service.run()
        self.api.decide.assert_not_called()
        self.assertTrue(self.store.closed)


class DryRunTest(unittest.TestCase):
    """--dry-run with the real schedule runner: nothing is written or published."""

    def test_dry_run_neither_stores_nor_publishes(self):
        store = FakeStore()
        api = mock.Mock(url="http://decision-api:8080/v1/decisions")
        api.decide.return_value = irrigate_decision()
        publisher = mock.Mock()
        service = DecisionService(store=store, api=api, contract=CONTRACT, publisher=publisher,
                                  clock=FakeClock(), interval_s=3600, dry_run=True)
        service.run(once=True)
        self.assertEqual(service.runners["bed-1"].outcome, "dry_run")
        self.assertEqual(len(service.runners["bed-1"].published), 4)
        self.assertEqual(store.inserted, [])
        publisher.publish.assert_not_called()

    def test_dry_run_hold(self):
        store = FakeStore()
        api = mock.Mock(url="http://decision-api:8080/v1/decisions")
        api.decide.return_value = hold_decision()
        service = DecisionService(store=store, api=api, contract=CONTRACT, publisher=None,
                                  clock=FakeClock(), interval_s=3600, dry_run=True)
        self.assertEqual(service.run_cycle(), {"hold": 1})
        self.assertEqual(store.inserted, [])


if __name__ == "__main__":
    unittest.main()

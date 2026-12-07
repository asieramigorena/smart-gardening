"""Irrigation commands: the contract rules decide whether the valve opens and which events are sent."""
import json
import unittest
from datetime import datetime, timedelta, timezone

from gardening_node import contract
from gardening_node.irrigation import Irrigation

VALIDATORS = contract.load_validators()
T0 = datetime(2026, 11, 28, 10, 30, tzinfo=timezone.utc)
CMD_A = "3f6c2a1e-8b4d-4c7a-9e21-5d0b7f9a1c34"
CMD_B = "9a1b7c2d-0e3f-4a5b-8c6d-7e8f9a0b1c2d"


def command(command_id=CMD_A, duration_s=120, zone="bed-1", expires_in=300, **overrides):
    body = {
        "schema_version": 1,
        "command_id": command_id,
        "action": "irrigate",
        "zone": zone,
        "duration_s": duration_s,
        "issued_at": contract.utc_timestamp(T0),
        "expires_at": contract.utc_timestamp(T0 + timedelta(seconds=expires_in)),
        **overrides,
    }
    return json.dumps(body).encode()


class FakeValve:
    def __init__(self):
        self.is_open = False
        self.openings = 0

    def open(self):
        self.is_open = True
        self.openings += 1

    def close(self):
        self.is_open = False


class FakeTimer:
    """Records the timer instead of running a thread; the test fires it."""

    created = []

    def __init__(self, interval, function, args=()):
        self.interval, self.function, self.args = interval, function, args
        self.cancelled = False
        FakeTimer.created.append(self)

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True

    def fire(self):
        self.function(*self.args)


class IrrigationTest(unittest.TestCase):
    def setUp(self):
        FakeTimer.created = []
        self.now = T0
        self.valve = FakeValve()
        self.events = []  # (decoded event, wait)
        self.irrigation = Irrigation(
            "bed-1", self.valve, lambda payload, wait=False: self.events.append((json.loads(payload), wait)),
            VALIDATORS, now=lambda: self.now, timer=FakeTimer,
        )

    def types(self):
        return [(e["type"], e.get("duration_s", e.get("reason"))) for e, _ in self.events]

    def test_valid_command_opens_the_valve_for_duration_s_and_reports_both_events(self):
        self.irrigation.handle(command(duration_s=120))
        self.assertTrue(self.valve.is_open)
        self.assertEqual(FakeTimer.created[0].interval, 120)

        self.now = T0 + timedelta(seconds=120)
        FakeTimer.created[0].fire()
        self.assertFalse(self.valve.is_open)
        self.assertEqual(self.types(), [("irrigation_started", 120), ("irrigation_finished", 120)])
        self.assertTrue(all(e["command_id"] == CMD_A for e, _ in self.events))

    def test_expired_command_is_rejected_without_opening(self):
        self.now = T0 + timedelta(seconds=301)
        self.irrigation.handle(command(expires_in=300))
        self.assertFalse(self.valve.is_open)
        self.assertEqual(self.types(), [("command_rejected", "expired")])

    def test_repeated_command_is_rejected_and_does_not_irrigate_again(self):
        self.irrigation.handle(command())
        self.irrigation.handle(command())  # QoS 1 redelivery
        self.assertEqual(self.valve.openings, 1)
        self.assertEqual(self.types(), [("irrigation_started", 120), ("command_rejected", "duplicate")])

    def test_repeated_command_after_finishing_is_still_a_duplicate(self):
        self.irrigation.handle(command(duration_s=10))
        self.now = T0 + timedelta(seconds=10)
        FakeTimer.created[0].fire()
        self.irrigation.handle(command(duration_s=10))
        self.assertEqual(self.valve.openings, 1)
        self.assertEqual(self.types()[-1], ("command_rejected", "duplicate"))

    def test_second_command_while_irrigating_is_rejected_as_busy_and_not_queued(self):
        self.irrigation.handle(command(CMD_A))
        self.irrigation.handle(command(CMD_B))
        self.assertEqual(self.valve.openings, 1)
        self.assertEqual(self.events[-1][0]["command_id"], CMD_B)
        self.assertEqual(self.types()[-1], ("command_rejected", "busy"))
        self.assertEqual(len(FakeTimer.created), 1)

    def test_command_breaking_the_schema_is_rejected_as_invalid(self):
        self.irrigation.handle(command(duration_s=0))  # contract: 1-900
        self.assertFalse(self.valve.is_open)
        self.assertEqual(self.types(), [("command_rejected", "invalid")])

    def test_command_that_expires_before_it_is_issued_is_invalid(self):
        self.irrigation.handle(command(expires_in=-60))
        self.assertEqual(self.types(), [("command_rejected", "invalid")])

    def test_command_for_another_zone_is_invalid(self):
        self.irrigation.handle(command(zone="bed-2"))
        self.assertFalse(self.valve.is_open)
        self.assertEqual(self.types(), [("command_rejected", "invalid")])

    def test_payload_without_a_valid_command_id_is_only_logged(self):
        for raw in (b"not json", b"[]", command(command_id="not-a-uuid")):
            with self.subTest(raw=raw[:20]):
                with self.assertLogs("gardening_node.irrigation", "ERROR"):
                    self.irrigation.handle(raw)
        self.assertEqual(self.events, [])
        self.assertFalse(self.valve.is_open)

    def test_stop_while_irrigating_closes_the_valve_and_reports_the_real_duration(self):
        self.irrigation.handle(command(duration_s=120))
        self.now = T0 + timedelta(seconds=45)
        self.irrigation.stop()
        self.assertFalse(self.valve.is_open)
        self.assertTrue(FakeTimer.created[0].cancelled)
        finished, wait = self.events[-1]
        self.assertEqual((finished["type"], finished["duration_s"]), ("irrigation_finished", 45))
        self.assertTrue(wait, "the last event must be delivered before disconnecting")

    def test_timer_of_a_stopped_irrigation_does_not_report_twice(self):
        self.irrigation.handle(command(duration_s=120))
        self.irrigation.stop()
        FakeTimer.created[0].fire()  # a timer that fired just as it was cancelled
        self.assertEqual([t for t, _ in self.types()].count("irrigation_finished"), 1)


if __name__ == "__main__":
    unittest.main()

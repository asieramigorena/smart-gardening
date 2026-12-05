"""Running a schedule: one command per opening, waiting for irrigation_finished in between."""

from __future__ import annotations

import unittest
import uuid
from datetime import timedelta

from decision.schedule import FINISH_MARGIN, ScheduleRunner
from decision.store import StoreError

from .helpers import CONTRACT, DECIDE_AT, FakeClock, FakeDevice, FakePublisher, decision_with, irrigate_decision

FIRST_ID = "3f6c2a1e-8b4d-4c7a-9e21-5d0b7f9a1c34"


class ScheduleTestCase(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.publisher = FakePublisher(self.clock)

    def run_schedule(self, decision, behaviour=(), dry_run=False, events=None):
        device = FakeDevice(self.clock, self.publisher, list(behaviour))
        runner = ScheduleRunner(
            zone="bed-1", device_id="pi-01", decision=decision, first_command_id=FIRST_ID, contract=CONTRACT,
            publisher=self.publisher, events=events or device, clock=self.clock, dry_run=dry_run, poll_s=10,
        )
        runner.run()  # synchronously: the thread itself is not started
        return runner


class ScheduleTest(ScheduleTestCase):
    def test_one_command_per_opening_after_each_finish(self):
        decision = decision_with([(0, 900), (15, 900), (30, 120)], valid_for_min=60)
        runner = self.run_schedule(decision, ["finish", "finish", "finish"])
        self.assertEqual(runner.outcome, "completed")
        self.assertEqual(len(self.publisher.sent), 3)
        commands = [command for _, command, _ in self.publisher.sent]
        self.assertEqual([c["duration_s"] for c in commands], [900, 900, 120])
        self.assertEqual(commands[0]["command_id"], FIRST_ID)          # the one stored in decisions
        self.assertEqual(len({c["command_id"] for c in commands}), 3)
        for _, command, when in self.publisher.sent:
            CONTRACT.check_command(command)
            uuid.UUID(command["command_id"])
            self.assertEqual(command["zone"], "bed-1")
            self.assertEqual(command["issued_at"], when.strftime("%Y-%m-%dT%H:%M:%SZ"))
            self.assertEqual(command["expires_at"], (when + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.assertEqual({device for device, _, _ in self.publisher.sent}, {"pi-01"})
        self.assertEqual(runner.published, [c["command_id"] for c in commands])

    def test_waits_for_start_at_and_for_the_previous_finish(self):
        decision = decision_with([(5, 300), (10, 300)], valid_for_min=60)
        self.run_schedule(decision, ["finish", "finish"])
        first, second = (when for _, _, when in self.publisher.sent)
        self.assertEqual(first, DECIDE_AT + timedelta(minutes=5))
        # start_at of the second is 10:40, but the first only finishes at 10:40 (+ up to one poll).
        self.assertGreaterEqual(second, first + timedelta(seconds=300))
        self.assertLess(second, first + timedelta(seconds=311))

    def test_rejected_command_cancels_the_rest(self):
        runner = self.run_schedule(decision_with([(0, 900), (15, 900), (30, 900)]), ["finish", "reject", "finish"])
        self.assertEqual(runner.outcome, "rejected")
        self.assertEqual(len(self.publisher.sent), 2)

    def test_no_finish_in_time_cancels_the_rest(self):
        runner = self.run_schedule(decision_with([(0, 600), (15, 600)]), ["silent", "finish"])
        self.assertEqual(runner.outcome, "timeout")
        self.assertEqual(len(self.publisher.sent), 1)
        self.assertGreaterEqual(self.clock.now(), DECIDE_AT + timedelta(seconds=600) + FINISH_MARGIN)
        self.assertLess(self.clock.now(), DECIDE_AT + timedelta(seconds=600) + FINISH_MARGIN + timedelta(seconds=11))

    def test_duplicate_rejection_after_start_keeps_waiting(self):
        runner = self.run_schedule(decision_with([(0, 300), (15, 300)]), ["duplicate", "finish"])
        self.assertEqual(runner.outcome, "completed")
        self.assertEqual(len(self.publisher.sent), 2)

    def test_schedule_continues_past_valid_until_once_started(self):
        # The API's example: two openings before valid_until (11:30), two after it.
        runner = self.run_schedule(irrigate_decision(), ["finish"] * 4)
        self.assertEqual(runner.outcome, "completed")
        self.assertEqual([c["duration_s"] for _, c, _ in self.publisher.sent], [900, 300, 900, 300])
        valid_until = DECIDE_AT + timedelta(minutes=60)
        self.assertGreater(self.publisher.sent[2][2], valid_until)
        self.assertEqual(self.publisher.sent[2][2], DECIDE_AT + timedelta(minutes=65))    # its start_at, 11:35

    def test_first_opening_after_valid_until_waters_nothing(self):
        runner = self.run_schedule(decision_with([(61, 300), (70, 300)], valid_for_min=60), ["finish", "finish"])
        self.assertEqual(runner.outcome, "expired")
        self.assertEqual(self.publisher.sent, [])

    def test_schedule_started_too_late_waters_nothing(self):
        self.clock.t = DECIDE_AT + timedelta(minutes=61)      # e.g. the service was busy or paused
        runner = self.run_schedule(decision_with([(0, 300), (15, 300)], valid_for_min=60), ["finish", "finish"])
        self.assertEqual(runner.outcome, "expired")
        self.assertEqual(self.publisher.sent, [])

    def test_late_finish_past_valid_until_does_not_stop_the_schedule(self):
        decision = decision_with([(0, 895), (15, 60)])
        decision["valid_until"] = "2026-11-19T10:44:58Z"
        # The first finishes at 10:44:55 and is seen at the 10:45:00 poll, after valid_until.
        runner = self.run_schedule(decision, ["finish", "finish"])
        self.assertEqual(runner.outcome, "completed")
        self.assertEqual(len(self.publisher.sent), 2)

    def test_timeout_after_valid_until_still_cancels_the_rest(self):
        runner = self.run_schedule(irrigate_decision(), ["finish", "finish", "silent", "finish"])
        self.assertEqual(runner.outcome, "timeout")
        self.assertEqual(len(self.publisher.sent), 3)

    def test_rejection_after_valid_until_still_cancels_the_rest(self):
        runner = self.run_schedule(irrigate_decision(), ["finish", "finish", "reject", "finish"])
        self.assertEqual(runner.outcome, "rejected")
        self.assertEqual(len(self.publisher.sent), 3)

    def test_shutdown_after_valid_until_publishes_no_more(self):
        device = FakeDevice(self.clock, self.publisher, ["finish", "finish", "finish", "finish"])
        valid_until = DECIDE_AT + timedelta(minutes=60)

        class StopAfterValidUntil:
            def command_events(inner, command_id):
                if self.clock.now() > valid_until:
                    self.clock.stop.set()
                return device.command_events(command_id)

        runner = self.run_schedule(irrigate_decision(), events=StopAfterValidUntil())
        self.assertEqual(runner.outcome, "stopped")
        self.assertEqual(len(self.publisher.sent), 3)

    def test_publish_error_cancels_the_rest(self):
        self.publisher.fail = True
        runner = self.run_schedule(decision_with([(0, 300), (15, 300)]), ["finish", "finish"])
        self.assertEqual(runner.outcome, "publish_failed")

    def test_database_errors_while_waiting_are_retried(self):
        device = FakeDevice(self.clock, self.publisher, ["finish"])
        calls = []

        class Flaky:
            def command_events(inner, command_id):
                calls.append(command_id)
                if len(calls) <= 2:
                    raise StoreError("database unavailable")
                return device.command_events(command_id)

        runner = self.run_schedule(decision_with([(0, 60)]), events=Flaky())
        self.assertEqual(runner.outcome, "completed")
        self.assertGreater(len(calls), 2)

    def test_shutdown_before_start_at_publishes_nothing(self):
        self.clock.stop.set()
        runner = self.run_schedule(decision_with([(5, 300)]), ["finish"])
        self.assertEqual(runner.outcome, "stopped")
        self.assertEqual(self.publisher.sent, [])

    def test_shutdown_while_waiting_publishes_no_more(self):
        device = FakeDevice(self.clock, self.publisher, ["silent", "finish"])

        class StopOnPoll:
            def command_events(inner, command_id):
                self.clock.stop.set()
                return device.command_events(command_id)

        runner = self.run_schedule(decision_with([(0, 300), (15, 300)]), events=StopOnPoll())
        self.assertEqual(runner.outcome, "stopped")
        self.assertEqual(len(self.publisher.sent), 1)


class DryRunScheduleTest(ScheduleTestCase):
    def test_dry_run_publishes_nothing_and_does_not_wait(self):
        runner = self.run_schedule(irrigate_decision(), dry_run=True)
        self.assertEqual(runner.outcome, "dry_run")
        self.assertEqual(self.publisher.sent, [])
        self.assertEqual(self.clock.waits, [])
        self.assertEqual(len(runner.published), 4)   # valid_until only limits the start

    def test_dry_run_first_opening_after_valid_until(self):
        runner = self.run_schedule(decision_with([(61, 300)], valid_for_min=60), dry_run=True)
        self.assertEqual(runner.outcome, "dry_run")
        self.assertEqual(runner.published, [])


if __name__ == "__main__":
    unittest.main()

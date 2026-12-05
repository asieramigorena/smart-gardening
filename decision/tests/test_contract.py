"""Validation of the API's answers and of the commands against docs/contracts."""

from __future__ import annotations

import unittest
import uuid
from datetime import timedelta

from decision.commands import build_command
from decision.contract import ContractError
from decision.request import build_request

from .helpers import CONTRACT, DECIDE_AT, hold_decision, irrigate_decision, reading

REQUEST = build_request("bed-1", "pi-01", DECIDE_AT, [reading(DECIDE_AT)], [])


class ResponseContractTest(unittest.TestCase):
    def test_examples_pass(self):
        CONTRACT.check_response(irrigate_decision(), REQUEST)
        CONTRACT.check_response(hold_decision(), REQUEST)

    def assertRefused(self, decision, message):
        with self.assertRaisesRegex(ContractError, message):
            CONTRACT.check_response(decision, REQUEST)

    def test_schema_breach(self):
        decision = hold_decision()
        del decision["model"]
        self.assertRefused(decision, "'model' is a required property")

    def test_irrigate_without_schedule(self):
        decision = hold_decision()
        decision["irrigate"] = True
        self.assertRefused(decision, "irrigate must be true exactly")

    def test_valve_s_mismatch(self):
        decision = irrigate_decision()
        decision["valve_s"] += 1
        self.assertRefused(decision, "valve_s must equal")

    def test_overlapping_openings(self):
        decision = irrigate_decision()
        decision["schedule"][1]["start_at"] = "2026-11-19T10:40:00Z"
        self.assertRefused(decision, "overlaps")

    def test_answer_for_another_node(self):
        decision = hold_decision()
        decision["device_id"] = "pi-02"
        self.assertRefused(decision, "device_id 'pi-02' is not 'pi-01'")

    def test_answer_for_another_instant(self):
        decision = hold_decision()
        decision["decided_at"] = "2026-11-19T09:30:00Z"
        self.assertRefused(decision, "does not echo decide_at")


class CommandContractTest(unittest.TestCase):
    def test_built_command_passes(self):
        command_id = str(uuid.uuid4())
        command = build_command(command_id, "bed-1", 900, DECIDE_AT + timedelta(microseconds=5))
        payload = CONTRACT.check_command(command)
        self.assertEqual(command, {
            "schema_version": 1, "command_id": command_id, "action": "irrigate", "zone": "bed-1",
            "duration_s": 900, "issued_at": "2026-11-19T10:30:00Z", "expires_at": "2026-11-19T10:40:00Z",
        })
        self.assertIn(b'"action":"irrigate"', payload)

    def test_duration_over_the_device_limit(self):
        with self.assertRaisesRegex(ContractError, "duration_s"):
            CONTRACT.check_command(build_command(str(uuid.uuid4()), "bed-1", 901, DECIDE_AT))

    def test_expires_before_issued(self):
        command = build_command(str(uuid.uuid4()), "bed-1", 60, DECIDE_AT)
        command["expires_at"] = command["issued_at"]
        with self.assertRaisesRegex(ContractError, "expires_at must be later"):
            CONTRACT.check_command(command)


if __name__ == "__main__":
    unittest.main()

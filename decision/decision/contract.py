"""Validation against the JSON Schemas in docs/contracts (the source of truth).

The schemas cannot express a few rules (docs/contracts/README.md, "Rules the schema cannot
express"); they are checked here on top of the schema, as test_contracts.py does.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import best_match
from referencing import Registry, Resource

from .timeutil import parse_utc

# decision_request/response reference readings and commands, so all of them are loaded.
KINDS = ("readings", "commands", "events", "decision_request", "decision_response")
DECISION_WINDOW = timedelta(hours=72)
MAX_COMMAND_BYTES = 8 * 1024  # contract rule 6 (MQTT payloads)


class ContractError(Exception):
    """The payload breaks the contract. The message says where and why."""


class Contract:
    def __init__(self, contracts_dir: Path):
        schemas = {kind: json.loads((contracts_dir / f"{kind}.schema.json").read_text()) for kind in KINDS}
        registry = Registry().with_resources(
            (schema["$id"], Resource.from_contents(schema)) for schema in schemas.values()
        )
        self._validators = {
            kind: Draft202012Validator(schema, registry=registry, format_checker=FormatChecker())
            for kind, schema in schemas.items()
        }

    def check_schema(self, kind: str, payload: object) -> None:
        error = best_match(self._validators[kind].iter_errors(payload))
        if error is not None:
            where = "/".join(str(part) for part in error.absolute_path) or "(root)"
            raise ContractError(f"{kind}: {where}: {error.message}")

    def check_request(self, request: dict) -> None:
        """Schema, plus: every reading and opening in the 72 h before decide_at, one reading per ts."""
        self.check_schema("decision_request", request)
        decide_at = parse_utc(request["decide_at"])
        instants = [r["ts"] for r in request["readings"]] + [o["started_at"] for o in request["valve_openings"]]
        for value in instants:
            if not decide_at - DECISION_WINDOW <= parse_utc(value) <= decide_at:
                raise ContractError(f"decision_request: {value} is outside the 72 h before decide_at")
        stamps = [parse_utc(r["ts"]) for r in request["readings"]]
        if len(stamps) != len(set(stamps)):
            raise ContractError("decision_request: two readings have the same ts")

    def check_response(self, response: dict, request: dict) -> None:
        """Schema, plus the cross-field rules, plus: it answers the request that was sent."""
        self.check_schema("decision_response", response)
        for field in ("zone", "device_id"):
            if response[field] != request[field]:
                raise ContractError(f"decision_response: {field} {response[field]!r} is not {request[field]!r}")
        decided_at = parse_utc(response["decided_at"])
        if decided_at != parse_utc(request["decide_at"]):
            raise ContractError("decision_response: decided_at does not echo decide_at")
        if parse_utc(response["valid_until"]) <= decided_at:
            raise ContractError("decision_response: valid_until must be later than decided_at")
        schedule = response["schedule"]
        if response["irrigate"] != bool(schedule):
            raise ContractError("decision_response: irrigate must be true exactly when the schedule has openings")
        if sum(o["duration_s"] for o in schedule) != response["valve_s"]:
            raise ContractError("decision_response: valve_s must equal the sum of the schedule's durations")
        free_from = decided_at
        for opening in schedule:
            start = parse_utc(opening["start_at"])
            if start < free_from:
                raise ContractError(
                    f"decision_response: opening at {opening['start_at']} starts before decided_at "
                    "or overlaps the previous one"
                )
            free_from = start + timedelta(seconds=opening["duration_s"])

    def check_command(self, command: dict) -> bytes:
        """Schema, expires_at after issued_at and the 8 KB limit. Returns the payload to publish."""
        self.check_schema("commands", command)
        if parse_utc(command["expires_at"]) <= parse_utc(command["issued_at"]):
            raise ContractError("commands: expires_at must be later than issued_at")
        payload = json.dumps(command, separators=(",", ":")).encode()
        if len(payload) > MAX_COMMAND_BYTES:
            raise ContractError(f"commands: payload is {len(payload)} bytes, over {MAX_COMMAND_BYTES}")
        return payload

"""
contract.py
The decision API's contract (docs/contracts/decision_*.schema.json): schema validation plus the rules
JSON Schema cannot express, for the request (answered with 400 / 422) and for our own response.

Written by Diego Revilla on 04-12-2026
Copyright University of Deusto
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from http import HTTPStatus
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

from core import Environment, Paths


class ContractError(ValueError):
    """A body that breaks the contract, with the HTTP status that answers it."""

    def __init__(self, status: HTTPStatus, title: str, detail: str):
        super().__init__(detail)
        self.status, self.title, self.detail = status, title, detail


class Contract:
    """Validators for the decision request and response."""

    REQUEST, RESPONSE = "decision_request", "decision_response"
    SCHEMAS = ("readings", "commands", REQUEST, RESPONSE)
    SUFFIX = ".schema.json"
    DIR_VARIABLE = "CONTRACTS_DIR"
    WINDOW = timedelta(hours=72)

    def __init__(self, directory: Path | None = None) -> None:
        self.directory = directory or Path(Environment.get(self.DIR_VARIABLE, str(Paths.CONTRACTS)))
        schemas = {name: json.loads((self.directory / f"{name}{self.SUFFIX}").read_text()) for name in self.SCHEMAS}
        registry = Registry().with_resources((s["$id"], Resource.from_contents(s)) for s in schemas.values())
        self.validators = {name: Draft202012Validator(schemas[name], registry=registry, format_checker=FormatChecker())
                           for name in (self.REQUEST, self.RESPONSE)}

    @staticmethod
    def parse_utc(value: str) -> datetime:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    @staticmethod
    def format_utc(value: datetime) -> str:
        return value.strftime("%Y-%m-%dT%H:%M:%SZ")

    def _schema_errors(self, name: str, body: dict) -> list[str]:
        return [f"{'/'.join(map(str, e.absolute_path)) or '(body)'}: {e.message}"
                for e in sorted(self.validators[name].iter_errors(body), key=lambda e: list(e.absolute_path))]

    def check_request(self, body) -> None:
        """raises ContractError: 400 for the schema, 422 for the window rules"""

        # the schema first: the rules below assume its shape
        if errors := self._schema_errors(self.REQUEST, body):
            raise ContractError(HTTPStatus.BAD_REQUEST, "Request breaks the schema", "; ".join(errors[:10]))

        decide_at = self.parse_utc(body["decide_at"])
        instants = [r["ts"] for r in body["readings"]] + [o["started_at"] for o in body["valve_openings"]]
        stamps = [self.parse_utc(r["ts"]) for r in body["readings"]]

        # every reading and opening lies in the 72 h before decide_at
        for value in instants:
            if not decide_at - self.WINDOW <= self.parse_utc(value) <= decide_at:
                raise ContractError(HTTPStatus.UNPROCESSABLE_ENTITY, "Outside the window",
                                    f"{value} is not within the 72 h before decide_at ({body['decide_at']})")

        if len(stamps) != len(set(stamps)):
            raise ContractError(HTTPStatus.UNPROCESSABLE_ENTITY, "Duplicate reading", "two readings have the same ts")

    def check_response(self, body: dict) -> None:
        """our own answer must keep the contract too (rule 7); a failure here is a bug"""

        if errors := self._schema_errors(self.RESPONSE, body):
            raise AssertionError("; ".join(errors[:10]))

        decided_at, schedule = self.parse_utc(body["decided_at"]), body["schedule"]
        free_from = decided_at

        # irrigate matches the schedule, which adds up to valve_s
        if body["irrigate"] != bool(schedule) or sum(o["duration_s"] for o in schedule) != body["valve_s"]:
            raise AssertionError("irrigate and valve_s must match the schedule")

        # openings start at decided_at or later and never overlap
        for opening in schedule:
            start = self.parse_utc(opening["start_at"])

            if start < free_from:
                raise AssertionError(f"opening at {opening['start_at']} overlaps or precedes the decision")

            free_from = start + timedelta(seconds=opening["duration_s"])

        if self.parse_utc(body["valid_until"]) <= decided_at:
            raise AssertionError("valid_until must be later than decided_at")

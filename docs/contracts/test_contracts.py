"""Check the message contract: schemas are valid and every example has the expected outcome.

Run from the repository root:

    python -m unittest discover -s docs/contracts -p "test_*.py"

Examples live in examples/valid and examples/invalid. The file name prefix (readings-,
commands-, events-, decision_request-, decision_response-) selects the schema. Every invalid
example must break exactly the rule its name describes, so keep each one to a single defect.
"""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import ValidationError
from referencing import Registry, Resource

CONTRACTS_DIR = Path(__file__).resolve().parent
EXAMPLES_DIR = CONTRACTS_DIR / "examples"
KINDS = ("readings", "commands", "events", "metrics", "decision_request", "decision_response")
MAX_PAYLOAD_BYTES = 8 * 1024                  # MQTT messages (rule 6)
MAX_HTTP_BODY_BYTES = 256 * 1024              # decision API bodies
HTTP_KINDS = ("decision_request", "decision_response")
DECISION_WINDOW = timedelta(hours=72)


def load_schemas() -> dict[str, dict]:
    return {kind: json.loads((CONTRACTS_DIR / f"{kind}.schema.json").read_text()) for kind in KINDS}


SCHEMAS = load_schemas()
REGISTRY = Registry().with_resources(
    (schema["$id"], Resource.from_contents(schema)) for schema in SCHEMAS.values()
)
VALIDATORS = {
    kind: Draft202012Validator(schema, registry=REGISTRY, format_checker=FormatChecker())
    for kind, schema in SCHEMAS.items()
}


def parse_utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def check_decision_request(payload: dict) -> None:
    """Every reading and opening lies in the 72 h before decide_at; one reading per timestamp."""
    decide_at = parse_utc(payload["decide_at"])
    instants = [r["ts"] for r in payload["readings"]] + [o["started_at"] for o in payload["valve_openings"]]
    for value in instants:
        if not decide_at - DECISION_WINDOW <= parse_utc(value) <= decide_at:
            raise ValidationError(f"{value} is outside the 72 h before decide_at")
    stamps = [parse_utc(r["ts"]) for r in payload["readings"]]
    if len(stamps) != len(set(stamps)):
        raise ValidationError("two readings have the same ts")


def check_decision_response(payload: dict) -> None:
    """irrigate matches the schedule, which adds up to valve_s, starts at decided_at or later and never overlaps."""
    decided_at = parse_utc(payload["decided_at"])
    schedule = payload["schedule"]
    if parse_utc(payload["valid_until"]) <= decided_at:
        raise ValidationError("valid_until must be later than decided_at")
    if payload["irrigate"] != bool(schedule):
        raise ValidationError("irrigate must be true exactly when the schedule has openings")
    if sum(o["duration_s"] for o in schedule) != payload["valve_s"]:
        raise ValidationError("valve_s must equal the sum of the schedule's durations")
    free_from = decided_at
    for opening in schedule:
        start = parse_utc(opening["start_at"])
        if start < free_from:
            raise ValidationError(f"opening at {opening['start_at']} starts before decided_at or overlaps the previous one")
        free_from = start + timedelta(seconds=opening["duration_s"])


CROSS_FIELD_CHECKS = {"decision_request": check_decision_request, "decision_response": check_decision_response}


def validate(kind: str, raw: bytes) -> None:
    """Apply the whole contract to a raw payload. Raises ValidationError if it breaks any rule."""
    limit = MAX_HTTP_BODY_BYTES if kind in HTTP_KINDS else MAX_PAYLOAD_BYTES
    if len(raw) > limit:
        raise ValidationError(f"payload is {len(raw)} bytes, the limit is {limit}")
    payload = json.loads(raw)
    VALIDATORS[kind].validate(payload)
    # Cross-field rules that JSON Schema cannot express.
    if kind == "commands" and parse_utc(payload["expires_at"]) <= parse_utc(payload["issued_at"]):
        raise ValidationError("expires_at must be later than issued_at")
    if kind in CROSS_FIELD_CHECKS:
        CROSS_FIELD_CHECKS[kind](payload)


def examples(outcome: str) -> list[Path]:
    return sorted((EXAMPLES_DIR / outcome).glob("*.json"))


def kind_of(path: Path) -> str:
    kind = path.name.split("-", 1)[0]
    if kind not in KINDS:
        raise AssertionError(f"{path.name}: name must start with one of {KINDS}")
    return kind


class SchemaTests(unittest.TestCase):
    def test_schemas_are_valid_draft_2020_12(self):
        for kind, schema in SCHEMAS.items():
            with self.subTest(kind=kind):
                self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
                Draft202012Validator.check_schema(schema)

    def test_every_kind_has_valid_and_invalid_examples(self):
        for outcome in ("valid", "invalid"):
            found = {kind_of(path) for path in examples(outcome)}
            self.assertEqual(found, set(KINDS), f"missing {outcome} examples")


class ExampleTests(unittest.TestCase):
    def test_valid_examples_pass(self):
        for path in examples("valid"):
            with self.subTest(example=path.name):
                validate(kind_of(path), path.read_bytes())

    def test_invalid_examples_fail(self):
        for path in examples("invalid"):
            with self.subTest(example=path.name):
                with self.assertRaises(ValidationError):
                    validate(kind_of(path), path.read_bytes())


class PayloadSizeTests(unittest.TestCase):
    def test_payload_over_8_kb_is_rejected(self):
        payload = json.loads((EXAMPLES_DIR / "valid" / "readings-full.json").read_bytes())
        raw = json.dumps(payload).encode()
        raw += b" " * (MAX_PAYLOAD_BYTES - len(raw))
        validate("readings", raw)  # exactly at the limit: accepted
        with self.assertRaises(ValidationError):
            validate("readings", raw + b" ")

    def test_decision_bodies_may_reach_256_kb(self):
        payload = json.loads((EXAMPLES_DIR / "valid" / "decision_request-minimal.json").read_bytes())
        raw = json.dumps(payload).encode()
        raw += b" " * (MAX_HTTP_BODY_BYTES - len(raw))
        validate("decision_request", raw)
        with self.assertRaises(ValidationError):
            validate("decision_request", raw + b" ")


if __name__ == "__main__":
    unittest.main()

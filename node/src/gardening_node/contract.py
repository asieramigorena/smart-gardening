"""Messages of docs/contracts (readings, commands, events), validated on both ends (rules 6 and 7)."""
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

SCHEMA_VERSION = 1
MAX_PAYLOAD_BYTES = 8 * 1024  # rule 6
KINDS = ("readings", "commands", "events", "metrics")
# node/src/gardening_node/contract.py -> repository root
_REPO = Path(__file__).resolve().parents[3]
CONTRACTS_DIR = Path(os.environ.get("SMART_GARDENING_CONTRACTS_DIR", _REPO / "docs" / "contracts"))
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class ContractError(Exception):
    pass


class InvalidCommand(ContractError):
    """A command that breaks the contract. `command_id` is None if it has no usable one."""

    def __init__(self, message, command_id=None):
        super().__init__(message)
        self.command_id = command_id


def load_validators(contracts_dir=None):
    """Validators for every kind. The schemas reference each other, so they share a registry."""
    directory = Path(contracts_dir or CONTRACTS_DIR)
    schemas = {}
    for kind in KINDS:
        path = directory / f"{kind}.schema.json"
        try:
            schemas[kind] = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            raise ContractError(f"cannot load the {kind} schema {path}: {exc}") from exc
        Draft202012Validator.check_schema(schemas[kind])
    registry = Registry().with_resources(
        (schema["$id"], Resource.from_contents(schema)) for schema in schemas.values()
    )
    return {
        kind: Draft202012Validator(schema, registry=registry, format_checker=FormatChecker())
        for kind, schema in schemas.items()
    }


def readings_validator(contracts_dir=None):
    return load_validators(contracts_dir)["readings"]


def utc_timestamp(moment):
    """RFC 3339 in UTC with a trailing Z, e.g. 2026-11-19T10:15:00Z (offsets are rejected)."""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


# Linear two-point calibration (our own approximation, not a published one): raw_dry reads
# theta_dry and raw_wet reads theta_wet, linear in between and beyond, clamped to 0-1. With the
# default points (0 and 1) it is the relative position between the dry and wet readings, which
# is the volumetric water content (theta = water volume / soil volume,
# https://es.wikipedia.org/wiki/Contenido_de_agua) only if the wet point means a content of 1.0.
# With theta measured in the bed's soil (SOIL_THETA_DRY / SOIL_THETA_WET, see node/README.md) it
# is theta, and it matches the decision API's calibration (devices.toml) when both use
# the same four numbers.
def volumetric_water_content(raw, dry, wet, theta_dry=0.0, theta_wet=1.0):
    """Raw ADC value as theta through the two calibration points (either polarity), clamped to 0-1."""
    if raw is None or dry is None or wet is None:
        return None
    theta = theta_dry + (raw - dry) * (theta_wet - theta_dry) / (wet - dry)
    return max(0.0, min(1.0, theta))


def soil_water_m3(raw, dry, wet, soil_volume_m3, theta_dry=0.0, theta_wet=1.0):
    """soil_moisture of the contract: water in the whole bed in m3 (theta x soil volume)."""
    vwc = volumetric_water_content(raw, dry, wet, theta_dry, theta_wet)
    if vwc is None or soil_volume_m3 is None:
        return None
    return round(vwc * soil_volume_m3, 4)  # 0.1 L resolution


def build_reading(device_id, zone, taken_at, sensor_values, soil_raw_dry=None, soil_raw_wet=None,
                  soil_bed_volume_m3=None, soil_theta_dry=0.0, soil_theta_wet=1.0):
    """Readings body. `taken_at` is a timezone-aware datetime; `sensor_values`
    comes from sensors.read_all()."""
    body = {
        "schema_version": SCHEMA_VERSION,
        "device_id": device_id,
        "zone": zone,
        "ts": utc_timestamp(taken_at),
        **sensor_values,
    }
    soil_moisture = soil_water_m3(
        sensor_values.get("soil_moisture_raw"), soil_raw_dry, soil_raw_wet, soil_bed_volume_m3,
        soil_theta_dry, soil_theta_wet,
    )
    if soil_moisture is not None:
        body["soil_moisture"] = soil_moisture
    return body


def build_metrics(device_id, taken_at, sample):
    """Metrics body. `sample` comes from metrics.collect()."""
    return {"schema_version": SCHEMA_VERSION, "device_id": device_id, "ts": utc_timestamp(taken_at), **sample}


def parse_command(raw, validator):
    """The command in an MQTT payload, or InvalidCommand (rule 5)."""
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise InvalidCommand(f"not valid JSON: {exc}") from None
    if not isinstance(data, dict):
        raise InvalidCommand("not a JSON object")
    command_id = data.get("command_id")
    if not (isinstance(command_id, str) and _UUID.fullmatch(command_id)):
        command_id = None
    if len(raw) > MAX_PAYLOAD_BYTES:
        raise InvalidCommand(f"payload is {len(raw)} bytes, the limit is {MAX_PAYLOAD_BYTES}", command_id)
    errors = sorted(validator.iter_errors(data), key=lambda e: list(e.path))
    if errors:
        raise InvalidCommand("; ".join(e.message for e in errors), command_id)
    if parse_utc(data["expires_at"]) <= parse_utc(data["issued_at"]):
        raise InvalidCommand("expires_at is not later than issued_at", command_id)
    return data


def build_event(command_id, event_type, at, duration_s=None, reason=None):
    """Events body: duration_s for irrigation_started/finished, reason for command_rejected."""
    body = {"schema_version": SCHEMA_VERSION, "command_id": command_id, "type": event_type, "ts": utc_timestamp(at)}
    if duration_s is not None:
        body["duration_s"] = duration_s
    if reason is not None:
        body["reason"] = reason
    return body


def encode(body, validator):
    """UTF-8 JSON of a valid message. Raises ContractError instead of sending a bad one."""
    errors = sorted(validator.iter_errors(body), key=lambda e: list(e.path))
    if errors:
        raise ContractError("; ".join(e.message for e in errors))
    raw = json.dumps(body).encode()
    if len(raw) > MAX_PAYLOAD_BYTES:
        raise ContractError(f"payload is {len(raw)} bytes, the limit is {MAX_PAYLOAD_BYTES}")
    return raw

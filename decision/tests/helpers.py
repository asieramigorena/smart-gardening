"""Shared fixtures: the contract, example decisions, a fake clock, store and publisher."""

from __future__ import annotations

import copy
import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from decision.contract import Contract

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTRACTS_DIR = REPO_ROOT / "docs" / "contracts"
CONTRACT = Contract(CONTRACTS_DIR)

# decided_at of the example decisions in docs/contracts/examples/valid.
DECIDE_AT = datetime(2026, 11, 19, 10, 30, tzinfo=timezone.utc)


def example(name: str) -> dict[str, Any]:
    return json.loads((CONTRACTS_DIR / "examples" / "valid" / f"{name}.json").read_text())


def irrigate_decision() -> dict[str, Any]:
    """Four openings: 10:30 (900 s), 10:45 (300 s), then 11:35 and 11:50, after valid_until (11:30)."""
    return example("decision_response-irrigate-pulses")


def hold_decision() -> dict[str, Any]:
    return example("decision_response-hold-rain")


def decision_with(schedule: list[tuple[int, int]], valid_for_min: int = 60) -> dict[str, Any]:
    """An irrigate decision whose openings start `minutes` after DECIDE_AT and last `seconds`."""
    decision = copy.deepcopy(irrigate_decision())
    decision["schedule"] = [
        {"start_at": utc(DECIDE_AT + timedelta(minutes=minutes)), "duration_s": seconds}
        for minutes, seconds in schedule
    ]
    decision["valve_s"] = sum(seconds for _, seconds in schedule)
    decision["valid_until"] = utc(DECIDE_AT + timedelta(minutes=valid_for_min))
    return decision


def utc(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def reading(ts: datetime, raw: int | None = 2000, **sensors: Any) -> dict[str, Any]:
    row = {"ts": ts, "soil_moisture_raw": raw, "soil_moisture": None, "light": None,
           "air_temp": None, "air_humidity": None}
    row.update(sensors)
    return row


class FakeClock:
    """Time only moves when someone waits; stop() makes every wait return True."""

    def __init__(self, start: datetime = DECIDE_AT):
        self.t = start
        self.stop = threading.Event()
        self.waits: list[float] = []

    def now(self) -> datetime:
        return self.t

    def wait(self, seconds: float) -> bool:
        if self.stop.is_set():
            return True
        self.waits.append(seconds)
        self.t += timedelta(seconds=max(0.0, seconds))
        return self.stop.is_set()

    @property
    def stopping(self) -> bool:
        return self.stop.is_set()


class FakePublisher:
    def __init__(self, clock: FakeClock, fail: bool = False):
        self.clock = clock
        self.fail = fail
        self.sent: list[tuple[str, dict[str, Any], datetime]] = []   # (device_id, command, when)

    def publish(self, device_id: str, payload: bytes) -> None:
        if self.fail:
            raise ConnectionError("endpoint unreachable")
        self.sent.append((device_id, json.loads(payload), self.clock.now()))


class FakeDevice:
    """irrigation_events as the device would report them, per command in publish order.

    behaviour[i] is "finish" (started, then finished when duration_s has passed), "reject"
    (command_rejected busy), "silent" (nothing ever) or "duplicate" (started plus a duplicate
    rejection, then finished).
    """

    def __init__(self, clock: FakeClock, publisher: FakePublisher, behaviour: list[str]):
        self.clock = clock
        self.publisher = publisher
        self.behaviour = behaviour

    def command_events(self, command_id: str) -> dict[str, dict[str, Any]]:
        for index, (_, command, when) in enumerate(self.publisher.sent):
            if command["command_id"] != command_id:
                continue
            kind = self.behaviour[index]
            if kind == "silent":
                return {}
            if kind == "reject":
                return {"command_rejected": {"type": "command_rejected", "duration_s": None, "reason": "busy"}}
            events = {"irrigation_started": {"type": "irrigation_started", "duration_s": command["duration_s"],
                                             "reason": None}}
            if kind == "duplicate":
                events["command_rejected"] = {"type": "command_rejected", "duration_s": None, "reason": "duplicate"}
            if self.clock.now() >= when + timedelta(seconds=command["duration_s"]):
                events["irrigation_finished"] = {"type": "irrigation_finished",
                                                 "duration_s": command["duration_s"], "reason": None}
            return events
        return {}

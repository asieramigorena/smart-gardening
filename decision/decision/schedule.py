"""Run the schedule of one decision: one command per opening, one after the other.

For each opening: wait until its start_at, publish the command, then wait for the device's
irrigation_finished before the next one. A command_rejected, no answer in time, a publish error or
a shutdown cancels the rest of the schedule. A command already on the device is not affected: its
own timer closes the valve.

valid_until is the deadline to START the schedule: if it has passed when the first opening is
due, nothing is published. Once the first command is out, the rest of the schedule runs even past
valid_until. The API's soak pauses (45 min) put the later pulses of a big dose after valid_until
(one hour after the decision); stopping there would cut every such dose to its first pulse, and the
next cycles would answer "recently irrigated" for min_interval_h (6 h, ControllerSettings in
ML/src/control/controller.py), leaving the zone with part of the dose until the model decides
again. Still to be confirmed with the decision API's owner; the API has not been changed.
"""

from __future__ import annotations

import logging
import threading
import uuid
from datetime import timedelta
from typing import Any, Protocol

from .commands import build_command, topic
from .contract import Contract, ContractError
from .store import StoreError
from .timeutil import format_utc, parse_utc

log = logging.getLogger(__name__)

FINISH_MARGIN = timedelta(minutes=5)   # wait duration_s + this for irrigation_finished
POLL_S = 10.0                          # how often irrigation_events is read while waiting


class Clock(Protocol):
    def now(self): ...
    def wait(self, seconds: float) -> bool: ...


class Publisher(Protocol):
    def publish(self, device_id: str, payload: bytes) -> None: ...


class Events(Protocol):
    def command_events(self, command_id: str) -> dict[str, dict[str, Any]]: ...


class ScheduleRunner(threading.Thread):
    def __init__(
        self,
        *,
        zone: str,
        device_id: str,
        decision: dict[str, Any],
        first_command_id: str,
        contract: Contract,
        publisher: Publisher | None,
        events: Events,
        clock: Clock,
        dry_run: bool = False,
        poll_s: float = POLL_S,
    ):
        super().__init__(name=f"schedule-{zone}", daemon=True)
        self.zone = zone
        self.device_id = device_id
        self.decision = decision
        self.first_command_id = first_command_id
        self.contract = contract
        self.publisher = publisher
        self.events = events
        self.clock = clock
        self.dry_run = dry_run
        self.poll_s = poll_s
        self.published: list[str] = []      # command_ids, in order
        self.outcome = "pending"

    def _fields(self, **extra: Any) -> dict[str, Any]:
        return {"zone": self.zone, "device_id": self.device_id, "decided_at": self.decision["decided_at"], **extra}

    def run(self) -> None:
        try:
            self.outcome = self._run()
        except Exception:  # never let a schedule thread die silently
            log.exception("schedule failed", extra={"fields": self._fields()})
            self.outcome = "error"
        level = logging.INFO if self.outcome in ("completed", "dry_run") else logging.WARNING
        log.log(level, "schedule ended", extra={"fields": self._fields(outcome=self.outcome, commands=self.published)})

    def _run(self) -> str:
        schedule = self.decision["schedule"]
        valid_until = parse_utc(self.decision["valid_until"])
        for index, opening in enumerate(schedule):
            start_at = parse_utc(opening["start_at"])
            duration_s = opening["duration_s"]
            command_id = self.first_command_id if index == 0 else str(uuid.uuid4())
            where = self._fields(opening=index + 1, of=len(schedule), start_at=opening["start_at"], duration_s=duration_s)

            if self.dry_run:
                # Nothing is published, so there is nothing to wait for: show the plan at once.
                if index == 0 and start_at > valid_until:
                    log.warning("dry run: schedule would not start, its first opening is after valid_until",
                                extra={"fields": {**where, "valid_until": self.decision["valid_until"]}})
                    return "dry_run"
                command = build_command(command_id, self.zone, duration_s, start_at)
                self.contract.check_command(command)
                log.info("dry run: command not published", extra={"fields": {**where, "topic": topic(self.device_id), "command": command}})
                self.published.append(command_id)
                continue

            if self.clock.wait((start_at - self.clock.now()).total_seconds()):
                log.info("schedule cancelled by shutdown", extra={"fields": where})
                return "stopped"
            now = self.clock.now()
            if index == 0 and now > valid_until:
                log.warning("schedule not started: the decision expired (valid_until) before its first opening",
                            extra={"fields": {**where, "valid_until": self.decision["valid_until"]}})
                return "expired"

            command = build_command(command_id, self.zone, duration_s, now)
            try:
                payload = self.contract.check_command(command)
            except ContractError as exc:
                log.error("command not sent, it breaks the contract", extra={"fields": {**where, "error": str(exc)}})
                return "invalid_command"
            try:
                self.publisher.publish(self.device_id, payload)
            except Exception as exc:  # botocore errors, network errors
                log.error("cannot publish command", extra={"fields": {**where, "command_id": command_id, "error": str(exc)}})
                return "publish_failed"
            self.published.append(command_id)
            log.info("command published", extra={"fields": {**where, "command_id": command_id, "topic": topic(self.device_id)}})

            outcome = self._wait_for_finish(command_id, duration_s, where)
            if outcome != "finished":
                if index + 1 < len(schedule):
                    log.warning("rest of the schedule cancelled",
                                extra={"fields": {**where, "command_id": command_id, "because": outcome,
                                                  "openings_cancelled": len(schedule) - index - 1}})
                return outcome
        return "dry_run" if self.dry_run else "completed"

    def _wait_for_finish(self, command_id: str, duration_s: int, where: dict[str, Any]) -> str:
        deadline = self.clock.now() + timedelta(seconds=duration_s) + FINISH_MARGIN
        while True:
            try:
                events = self.events.command_events(command_id)
            except StoreError as exc:
                log.warning("cannot read irrigation_events, retrying", extra={"fields": {**where, "error": str(exc)}})
                events = {}
            if "irrigation_finished" in events:
                log.info("irrigation finished", extra={"fields": {
                    **where, "command_id": command_id, "valve_s": events["irrigation_finished"]["duration_s"]}})
                return "finished"
            # A command_rejected after irrigation_started is a duplicate delivery: keep waiting.
            if "command_rejected" in events and "irrigation_started" not in events:
                log.warning("command rejected by the device", extra={"fields": {
                    **where, "command_id": command_id, "reason": events["command_rejected"]["reason"]}})
                return "rejected"
            remaining = (deadline - self.clock.now()).total_seconds()
            if remaining <= 0:
                log.warning("no irrigation_finished in time", extra={"fields": {
                    **where, "command_id": command_id, "deadline": format_utc(deadline),
                    "events": sorted(events)}})
                return "timeout"
            if self.clock.wait(min(self.poll_s, remaining)):
                log.info("stopped waiting for irrigation_finished: shutting down",
                         extra={"fields": {**where, "command_id": command_id}})
                return "stopped"

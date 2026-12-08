"""Main loop: every cycle, ask the decision API about each node, store the answer, run the schedule.

When in doubt, do not irrigate (ML/src/service/README.md): any error before the decision is
stored (database, API, contract) skips the node until the next cycle.
"""

from __future__ import annotations

import logging
import time
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable

from .api import DecisionApi, DecisionApiError
from .contract import Contract, ContractError
from .request import MAX_OPENINGS, MAX_READINGS, build_request, window
from .schedule import ScheduleRunner
from .store import Store, StoreError
from .timeutil import Clock, parse_utc

log = logging.getLogger(__name__)

VALVE_MAX_S = 900                       # commands.schema.json: duration_s maximum
RUNNING_MARGIN = timedelta(minutes=5)   # an irrigation_started older than VALVE_MAX_S + this is over
TEST_ZONE = "e2e-test"                  # tools/e2e_check's zone: no valve, never decided on
HEARTBEAT_S = 30.0
JOIN_TIMEOUT_S = 10.0


def decision_row(decision: dict[str, Any], command_id: str | None) -> dict[str, Any]:
    """The `decisions` row of an API answer. duration_s is NULL when holding (CHECK >= 1)."""
    irrigate = decision["irrigate"]
    return {
        "zone_id": decision["zone"],
        "decided_at": parse_utc(decision["decided_at"]),
        "irrigate": irrigate,
        "duration_s": decision["valve_s"] if irrigate else None,
        "water_l": decision["water_l"],
        # "<rule>: <sentence>": Grafana reads the rule from the prefix (split_part(reason, ':', 1))
        # and counts rain skips with reason LIKE 'rain expected:%', so keep the rule first.
        "reason": f"{decision['rule']}: {decision['reason']}",
        "model_version": decision["model"]["version"],
        "command_id": command_id if irrigate else None,
    }


class DecisionService:
    def __init__(
        self,
        *,
        store: Store,
        api: DecisionApi,
        contract: Contract,
        publisher: Any,
        clock: Clock,
        interval_s: float,
        dry_run: bool = False,
        health_file: Path | None = None,
        runner_factory: Callable[..., ScheduleRunner] = ScheduleRunner,
    ):
        self.store = store
        self.api = api
        self.contract = contract
        self.publisher = publisher
        self.clock = clock
        self.interval_s = interval_s
        self.dry_run = dry_run
        self.health_file = health_file
        self.runner_factory = runner_factory
        self.runners: dict[str, ScheduleRunner] = {}

    # --- lifecycle -------------------------------------------------------------------------

    def run(self, once: bool = False) -> None:
        log.info("decision service started", extra={"fields": {
            "api_url": self.api.url, "interval_min": self.interval_s / 60, "once": once, "dry_run": self.dry_run}})
        try:
            while not self.clock.stopping:
                started = time.monotonic()
                self.run_cycle()
                if once:
                    self.wait_for_schedules()
                    break
                self.idle(self.interval_s - (time.monotonic() - started))
        finally:
            self.shutdown()

    def idle(self, seconds: float) -> None:
        """Wait for the next cycle, touching the heartbeat so the health check sees the loop alive."""
        end = time.monotonic() + max(0.0, seconds)
        while True:
            self.heartbeat()
            remaining = end - time.monotonic()
            if remaining <= 0 or self.clock.wait(min(HEARTBEAT_S, remaining)):
                return

    def wait_for_schedules(self) -> None:
        """--once: the schedules run in threads, so wait for them before exiting."""
        for runner in list(self.runners.values()):
            while runner.is_alive():
                self.heartbeat()
                runner.join(HEARTBEAT_S)

    def shutdown(self) -> None:
        pending = [runner for runner in self.runners.values() if runner.is_alive()]
        if pending:
            log.info("cancelling pending schedules", extra={"fields": {"zones": [r.zone for r in pending]}})
        for runner in pending:
            runner.join(JOIN_TIMEOUT_S)
        self.store.close()
        log.info("decision service stopped")

    def heartbeat(self) -> None:
        if self.health_file is not None:
            self.health_file.touch()

    # --- one cycle -------------------------------------------------------------------------

    def run_cycle(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        try:
            devices = self.store.devices()
        except StoreError as exc:
            log.error("cannot list devices, cycle skipped", extra={"fields": {"error": str(exc)}})
            return counts
        # The query already leaves the test zone out; this guard keeps it out if the query changes.
        devices = [device for device in devices if device["zone_id"] != TEST_ZONE]
        for device in devices:
            if self.clock.stopping:
                break
            self.heartbeat()
            outcome = self.decide(device["device_id"], device["zone_id"])
            counts[outcome] = counts.get(outcome, 0) + 1
        self.heartbeat()
        log.info("cycle done", extra={"fields": {"devices": len(devices), **counts}})
        return counts

    def zone_busy(self, zone: str) -> bool:
        runner = self.runners.get(zone)
        return runner is not None and runner.is_alive()

    def decide(self, device_id: str, zone: str) -> str:
        """Decide for one node. Returns what happened, for the cycle summary."""
        decide_at = self.clock.now().replace(microsecond=0)
        fields: dict[str, Any] = {"zone": zone, "device_id": device_id}

        if self.zone_busy(zone):
            log.info("zone skipped: its previous schedule is still running", extra={"fields": fields})
            return "skipped"
        since, until = window(decide_at)
        try:
            running = self.store.running_irrigation(zone, decide_at - timedelta(seconds=VALVE_MAX_S) - RUNNING_MARGIN)
            if running:
                log.info("zone skipped: an irrigation is in progress",
                         extra={"fields": {**fields, "command_id": running["command_id"],
                                           "started_at": running["started_at"]}})
                return "skipped"
            readings = self.store.readings(device_id, zone, since, until, MAX_READINGS)
            openings = self.store.openings(zone, since, until, MAX_OPENINGS)
        except StoreError as exc:
            log.error("cannot read the database, node skipped", extra={"fields": {**fields, "error": str(exc)}})
            return "error"

        request = build_request(zone, device_id, decide_at, readings, openings)
        if request is None:
            log.warning("no readings in the last 72 h, API not called", extra={"fields": fields})
            return "no_readings"
        fields.update(readings=len(request["readings"]), valve_openings=len(request["valve_openings"]))
        try:
            self.contract.check_request(request)
        except ContractError as exc:
            log.error("request breaks the contract, API not called", extra={"fields": {**fields, "error": str(exc)}})
            return "error"

        try:
            decision = self.api.decide(request)
        except DecisionApiError as exc:
            message = ("decision API failed, retrying next cycle; not irrigating" if exc.transient
                       else "decision API refused the request; not irrigating")
            log.error(message, extra={"fields": {**fields, **exc.fields()}})
            return "api_error"
        try:
            self.contract.check_response(decision, request)
        except ContractError as exc:
            log.error("decision breaks the contract; not irrigating", extra={"fields": {**fields, "error": str(exc)}})
            return "api_error"

        for warning in decision["warnings"]:
            log.warning("decision warning", extra={"fields": {**fields, **warning}})
        command_id = str(uuid.uuid4()) if decision["irrigate"] else None
        row = decision_row(decision, command_id)
        summary = {**fields, "irrigate": decision["irrigate"], "rule": decision["rule"],
                   "valve_s": decision["valve_s"], "water_l": decision["water_l"],
                   "openings": len(decision["schedule"]), "model_version": row["model_version"],
                   "reason": row["reason"], "command_id": command_id}

        if self.dry_run:
            log.info("dry run: decision not stored", extra={"fields": summary})
        else:
            try:
                summary["decision_id"] = self.store.insert_decision(row)
            except StoreError as exc:
                log.error("cannot store the decision; not irrigating", extra={"fields": {**summary, "error": str(exc)}})
                return "error"
            log.info("decision stored", extra={"fields": summary})

        if not decision["irrigate"]:
            return "hold"
        runner = self.runner_factory(
            zone=zone, device_id=device_id, decision=decision, first_command_id=command_id,
            contract=self.contract, publisher=self.publisher, events=self.store, clock=self.clock,
            dry_run=self.dry_run,
        )
        self.runners[zone] = runner
        runner.start()
        return "irrigate"

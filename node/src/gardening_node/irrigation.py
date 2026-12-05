"""Irrigation commands of docs/contracts: open the valve for duration_s and report events."""
import logging
import threading
from datetime import datetime, timezone

from . import contract

logger = logging.getLogger(__name__)

MAX_DURATION_S = 900  # contract: duration_s 1-900


class Irrigation:
    """Applies the contract rules to each command: one irrigation at a time, and
    expired, repeated or invalid commands are rejected with a command_rejected event.

    `publish_event(payload, wait=False)` sends an encoded event; commands arrive on
    the MQTT network thread and the valve closes on a timer thread, hence the lock.
    """

    def __init__(self, zone, valve, publish_event, validators,
                 now=lambda: datetime.now(timezone.utc), timer=threading.Timer):
        self.zone = zone
        self._valve = valve
        self._publish = publish_event
        self._commands = validators["commands"]
        self._events = validators["events"]
        self._now = now
        self._timer = timer
        self._lock = threading.Lock()
        self._seen = {}  # command_id -> expires_at, remembered at least until it expires (rule 3)
        self._active = None  # (command_id, started_at, timer) while the valve is open

    def handle(self, raw):
        """Process one command payload."""
        with self._lock:
            now = self._now()
            try:
                command = contract.parse_command(raw, self._commands)
            except contract.InvalidCommand as exc:
                if exc.command_id is None:
                    logger.error("command ignored, it has no valid command_id: %s", exc)
                else:
                    self._reject(exc.command_id, "invalid", now, exc)
                return

            command_id = command["command_id"]
            expires_at = contract.parse_utc(command["expires_at"])
            self._seen = {cid: exp for cid, exp in self._seen.items() if exp > now}
            if command["zone"] != self.zone:
                self._reject(command_id, "invalid", now, f"zone {command['zone']!r} is not {self.zone!r}")
            elif command_id in self._seen:
                self._reject(command_id, "duplicate", now, "already received")
            elif now > expires_at:
                self._reject(command_id, "expired", now, f"expired at {command['expires_at']}")
            elif self._active:
                self._seen[command_id] = expires_at
                self._reject(command_id, "busy", now, f"zone busy with {self._active[0]}")
            else:
                self._seen[command_id] = expires_at
                self._open(command_id, command["duration_s"], now)

    def stop(self):
        """Close the valve if it is open (service shutdown) and report the real duration."""
        with self._lock:
            if self._active:
                self._active[2].cancel()
                self._close(self._active[0], wait=True)

    def _open(self, command_id, duration_s, now):
        self._valve.open()
        timer = self._timer(duration_s, self._finish, args=(command_id,))
        timer.daemon = True
        self._active = (command_id, now, timer)
        logger.info("irrigating %s for %s s (command %s)", self.zone, duration_s, command_id)
        self._emit(contract.build_event(command_id, "irrigation_started", now, duration_s=duration_s))
        timer.start()

    def _finish(self, command_id):
        with self._lock:
            if self._active and self._active[0] == command_id:
                self._close(command_id)

    def _close(self, command_id, wait=False):
        """Valve closed by the local timer, so it closes even without a connection."""
        _, started_at, _ = self._active
        self._active = None
        self._valve.close()
        now = self._now()
        duration_s = min(MAX_DURATION_S, max(0, round((now - started_at).total_seconds())))
        logger.info("irrigation finished after %s s (command %s)", duration_s, command_id)
        self._emit(contract.build_event(command_id, "irrigation_finished", now, duration_s=duration_s), wait)

    def _reject(self, command_id, reason, now, detail):
        logger.warning("command %s rejected (%s): %s", command_id, reason, detail)
        self._emit(contract.build_event(command_id, "command_rejected", now, reason=reason))

    def _emit(self, event, wait=False):
        try:
            payload = contract.encode(event, self._events)
        except contract.ContractError as exc:  # rule 7: never send a message that breaks the contract
            logger.error("event not sent, it breaks the contract: %s", exc)
            return
        self._publish(payload, wait=wait)

"""Synthetic readings for the calibration check (tools/calibration/README.md).

Publishes KNOWN sensor values, hour by hour and backdated so the whole series is already in the
past, through the node's real contract code (build_reading, build_event, encode): the soil
conversion, rounding and validation are the ones of the service. Two plans:

- staircase: raw counts swept across the ADC range, to compare the node's and the ML's scales;
- scenario:  120 h of a bed going through every condition the ML must handle (moist, drying,
             dry, watered, a hot day, a frosty night, a probe fault, ...), with valve openings,
             written in θ and encoded to raw counts with the ML's calibration of the device.

It publishes on a plain MQTT broker of the local test stack (reached through `ssh -R`), never on
AWS IoT Core: the backdated readings would pollute the real history. It writes a manifest of
everything it sent, which the laptop-side checker compares with what the ML service used.

    PYTHONPATH=node/src python -m gardening_node.synthetic --broker localhost:11883 --manifest /tmp/m.json
"""
import argparse
import json
import logging
import math
import random
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from . import contract
from .config import ConfigError, NodeConfig, load_config

logger = logging.getLogger(__name__)

QOS = 1
PUBACK_TIMEOUT_S = 10
DEFAULT_LEVELS = 24
MAX_RAW = 4095
# Minutes before the end of its hour at which each reading of an hour is taken, and at which the
# checker asks for a decision: every reading of an hour falls in one hourly bin of the ML
# service (closed on the right), and the decision sees that hour as its newest.
READING_OFFSETS_MIN = (55, 40, 25, 10)
DECIDE_OFFSET_MIN = 5
# Staircase: the sweep of each field, first level to last (readings.schema.json ranges). The soil
# dries from the wettest count to the driest: the ML service distrusts θ that rises in a dry hour
# without irrigation, so a rising staircase would be flagged as a faulty probe.
SWEEPS = {
    "soil_moisture_raw": (4095, 0),
    "air_temp": (-5.0, 35.0),
    "air_humidity": (20.0, 90.0),
    "light": (0.0, 100.0),
}
# Scenario: a valve opening is one or more commands of at most 900 s (commands.schema.json),
# started this many minutes after the hour begins, before the hour's first reading.
OPENING_START_MIN = 1
OPENING_COMMAND_S = 900
NOISE_COUNTS = (-1, 0, 0, 1)  # ±1 ADC count, so no hour repeats exactly (the ML flags stuck probes)


@dataclass(frozen=True)
class Phase:
    """A stretch of the scenario: θ goes linearly from `theta` to `theta_end` over `hours`.

    theta None is a probe fault (the raw count is sent as null). `watered` opens the valve at
    the start of the phase's first hour. `expect` lists the decision rules the phase is meant to
    provoke (decision_response.schema.json `rule`); the checker reports whether one was seen.
    """

    name: str
    hours: int
    theta: float | None
    theta_end: float | None
    air: str = "mild"
    watered: bool = False
    expect: tuple = ()


# The bed-1 soil is loam (ML/config/garden.toml): θ_WP 0.12, emergency at θ ≤ 0.16, θ_FC 0.25.
# The first 48 h are history only; the ML is asked every hour of the last 72 h, so each request
# has a full window and the live weather forecast (Open-Meteo keeps the past 3 days) covers it.
SCENARIO = (
    Phase("history", 46, 0.245, 0.228),
    Phase("history, watered", 2, 0.272, 0.270, watered=True),
    Phase("moist", 8, 0.268, 0.252, expect=("at field capacity",)),
    Phase("drying", 12, 0.250, 0.215, expect=("no need", "refill", "rain expected")),
    Phase("dry", 8, 0.212, 0.185, expect=("refill", "rain expected")),
    Phase("watered", 6, 0.248, 0.240, watered=True, expect=("recently irrigated",)),
    Phase("hot day", 14, 0.236, 0.150, air="hot", expect=("emergency",)),
    Phase("frost night", 10, 0.148, 0.140, air="cold", expect=("frost guard",)),
    Phase("probe fault", 6, None, None, expect=("sensor fault",)),
    Phase("probe back, dry", 1, 0.138, 0.138, expect=("emergency",)),
    Phase("watered again", 7, 0.250, 0.242, watered=True, expect=("recently irrigated",)),
)
HISTORY_HOURS = 48
# Air temperature per kind of day: mean and half the daily swing (°C), warmest at 15:00 UTC. The
# swings are small enough that every hour of a hot day is hot and every hour of a frost night freezes.
AIR = {"mild": (12.0, 5.0), "hot": (35.0, 3.0), "cold": (-1.0, 1.5)}
WARMEST_HOUR = 15


@dataclass(frozen=True)
class Level:
    """One hour of the plan: its readings (time, sensor values) and the valve openings in it."""

    index: int
    hour_end: datetime
    samples: tuple
    decide: bool = True
    phase: str = ""
    theta: float | None = None
    openings: tuple = ()
    expect: tuple = field(default=())

    @property
    def decide_at(self):
        return self.hour_end - timedelta(minutes=DECIDE_OFFSET_MIN)

    @property
    def times(self):
        return tuple(t for t, _ in self.samples)

    @property
    def values(self):
        """the values of the hour's last reading"""
        return self.samples[-1][1]


def hour_times(hour_end):
    return tuple(hour_end - timedelta(minutes=m) for m in READING_OFFSETS_MIN)


def last_full_hour(now):
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


class SyntheticPlan:
    """The staircase: `levels` hours ending at the last full hour before `now`."""

    kind = "staircase"

    def __init__(self, levels=DEFAULT_LEVELS, now=None):
        if levels < 2:
            raise ValueError("a sweep needs at least 2 levels")
        self.count = levels
        self.end = last_full_hour(now)

    @staticmethod
    def value(field, index, count):
        """The value of `field` at level `index`: linear from the sweep's first to its last value."""
        low, high = SWEEPS[field]
        value = low + (high - low) * index / (count - 1)

        return int(round(value)) if isinstance(low, int) else round(value, 1)

    def levels(self):
        start = self.end - timedelta(hours=self.count)
        levels = []

        for k in range(self.count):
            end = start + timedelta(hours=k + 1)
            values = {f: self.value(f, k, self.count) for f in SWEEPS}
            levels.append(Level(k, end, tuple((t, values) for t in hour_times(end))))

        return levels


class MlCalibration:
    """The ML's two-point map of this device (ML/config/devices.toml), used backwards: θ → raw."""

    def __init__(self, raw_dry, raw_wet, theta_dry, theta_wet):
        self.raw_dry, self.raw_wet, self.theta_dry, self.theta_wet = raw_dry, raw_wet, theta_dry, theta_wet

    @classmethod
    def parse(cls, text):
        """from 'raw_dry,raw_wet,theta_dry,theta_wet'"""
        raw_dry, raw_wet, theta_dry, theta_wet = (float(v) for v in text.split(","))
        if raw_dry == raw_wet or theta_dry == theta_wet:
            raise ValueError("the ML calibration needs two distinct points")

        return cls(raw_dry, raw_wet, theta_dry, theta_wet)

    def raw(self, theta):
        slope = (self.raw_wet - self.raw_dry) / (self.theta_wet - self.theta_dry)

        return min(MAX_RAW, max(0, int(round(self.raw_dry + (theta - self.theta_dry) * slope))))

    def as_dict(self):
        return {"raw_dry": self.raw_dry, "raw_wet": self.raw_wet, "theta_dry": self.theta_dry, "theta_wet": self.theta_wet}


class ScenarioPlan:
    """The scenario: every phase of SCENARIO, hour by hour, ending at the last full hour before `now`."""

    kind = "scenario"

    def __init__(self, calibration, now=None, phases=SCENARIO, seed=7):
        self.calibration, self.phases, self.seed = calibration, phases, seed
        self.end = last_full_hour(now)
        self.count = sum(p.hours for p in phases)

    @staticmethod
    def air(kind, at):
        """air temperature (°C), relative humidity (%) and light (%) at a moment of a kind of day"""
        mean, swing = AIR[kind]
        temp = round(mean + swing * math.cos(2 * math.pi * (at.hour + at.minute / 60 - WARMEST_HOUR) / 24), 1)
        humidity = round(min(95.0, max(20.0, 85.0 - 1.5 * (temp - 5.0))), 1)
        daylight = math.sin(math.pi * (at.hour + at.minute / 60 - 7) / 10)

        return temp, humidity, round(max(0.0, 100.0 * daylight), 1)

    def _sample(self, phase, theta, at, rng):
        temp, humidity, light = self.air(phase.air, at)
        raw = None if theta is None else min(MAX_RAW, max(0, self.calibration.raw(theta) + rng.choice(NOISE_COUNTS)))

        return {"soil_moisture_raw": raw, "light": light, "air_temp": temp, "air_humidity": humidity}

    def _openings(self, phase, hour_end):
        """the commands that open the valve at the start of a watered phase: 2 × 900 s"""
        start = hour_end - timedelta(hours=1) + timedelta(minutes=OPENING_START_MIN)

        return tuple((start + timedelta(seconds=i * OPENING_COMMAND_S), OPENING_COMMAND_S) for i in range(2))

    def levels(self):
        rng = random.Random(self.seed)
        hour_end = self.end - timedelta(hours=self.count)
        levels, k = [], 0

        # every hour of every phase, θ linear within the phase
        for phase in self.phases:
            for h in range(phase.hours):
                hour_end += timedelta(hours=1)
                share = h / max(phase.hours - 1, 1)
                theta = None if phase.theta is None else round(phase.theta + (phase.theta_end - phase.theta) * share, 4)
                samples = tuple((t, self._sample(phase, theta, t, rng)) for t in hour_times(hour_end))
                openings = self._openings(phase, hour_end) if phase.watered and h == 0 else ()
                levels.append(Level(k, hour_end, samples, decide=k >= HISTORY_HOURS, phase=phase.name, theta=theta,
                                    openings=openings, expect=phase.expect))
                k += 1

        return levels


class SyntheticNode:
    """Builds the messages of a plan exactly as the service does (same soil settings)."""

    def __init__(self, device_id, zone, soil_raw_dry, soil_raw_wet, soil_bed_volume_m3, validators,
                 soil_theta_dry=0.0, soil_theta_wet=1.0):
        self.device_id, self.zone = device_id, zone
        self.soil = {"soil_raw_dry": soil_raw_dry, "soil_raw_wet": soil_raw_wet,
                     "soil_bed_volume_m3": soil_bed_volume_m3,
                     "soil_theta_dry": soil_theta_dry, "soil_theta_wet": soil_theta_wet}
        self.validators = validators

    def topic(self, kind):
        return f"smart-gardening/{self.device_id}/{kind}"

    def readings(self, level):
        """The validated readings of one hour."""
        return [
            json.loads(contract.encode(contract.build_reading(self.device_id, self.zone, t, values, **self.soil),
                                       self.validators["readings"]))
            for t, values in level.samples
        ]

    def events(self, level):
        """irrigation_started / irrigation_finished of each opening of the hour, as the valve reports them"""
        events = []

        for start, duration_s in level.openings:
            command_id = str(uuid.uuid4())
            for kind, at in (("irrigation_started", start), ("irrigation_finished", start + timedelta(seconds=duration_s))):
                body = contract.build_event(command_id, kind, at, duration_s=duration_s)
                events.append(json.loads(contract.encode(body, self.validators["events"])))

        return events

    def manifest(self, plan, run_id, extra=None):
        """Everything the checker needs: the node's soil settings and every message, per hour."""
        return {
            "run_id": run_id,
            "plan": plan.kind,
            "device_id": self.device_id,
            "zone": self.zone,
            "node": self.soil,
            **(extra or {}),
            "levels": [
                {"index": lv.index, "decide_at": contract.utc_timestamp(lv.decide_at), "decide": lv.decide,
                 "phase": lv.phase, "theta": lv.theta, "expect": list(lv.expect), "values": lv.values,
                 "readings": self.readings(lv), "events": self.events(lv)}
                for lv in plan.levels()
            ],
        }


class LocalBroker:
    """Plain MQTT (no TLS) to the local test stack's broker."""

    def __init__(self, address, client_id):
        import paho.mqtt.client as mqtt

        host, _, port = address.rpartition(":")
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
        self.client.connect(host or "localhost", int(port))
        self.client.loop_start()

    def publish(self, topic, payload):
        """Publish and wait for the PUBACK; raises if the broker does not acknowledge it."""
        info = self.client.publish(topic, payload, qos=QOS)
        info.wait_for_publish(PUBACK_TIMEOUT_S)

        if not info.is_published():
            raise TimeoutError(f"no PUBACK for {topic} within {PUBACK_TIMEOUT_S} s")

    def close(self):
        self.client.disconnect()
        self.client.loop_stop()


def node_from_config(args, validators):
    """The node's identity and soil settings from node.env; --device/--zone override them."""
    try:
        cfg = load_config()
    except ConfigError as exc:
        if not (args.device and args.zone):
            raise ConfigError(f"{exc}; or pass --device and --zone") from exc
        logger.warning("no node config (%s): default soil settings", exc)
        cfg = None

    return SyntheticNode(
        args.device or cfg.thing_name, args.zone or cfg.zone,
        cfg.soil_raw_dry if cfg else NodeConfig.soil_raw_dry,
        cfg.soil_raw_wet if cfg else NodeConfig.soil_raw_wet,
        cfg.soil_bed_volume_m3 if cfg else NodeConfig.soil_bed_volume_m3,
        validators,
        cfg.soil_theta_dry if cfg else NodeConfig.soil_theta_dry,
        cfg.soil_theta_wet if cfg else NodeConfig.soil_theta_wet,
    )


def build_plan(args):
    now = contract.parse_utc(args.now) if args.now else None

    if args.plan == "scenario":
        if not args.ml_calibration:
            raise ValueError("--plan scenario needs --ml-calibration raw_dry,raw_wet,theta_dry,theta_wet")
        calibration = MlCalibration.parse(args.ml_calibration)
        return ScenarioPlan(calibration, now), {"ml_calibration": calibration.as_dict()}

    return SyntheticPlan(args.levels, now), {}


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--broker", help="host:port of the LOCAL test broker (plain MQTT)")
    parser.add_argument("--manifest", required=True, help="where to write what was sent (JSON)")
    parser.add_argument("--plan", choices=("staircase", "scenario"), default="staircase")
    parser.add_argument("--levels", type=int, default=DEFAULT_LEVELS, help="hours of the staircase")
    parser.add_argument("--ml-calibration", help="scenario: the ML's raw_dry,raw_wet,theta_dry,theta_wet of the device")
    parser.add_argument("--now", help="UTC time the series ends at (default: this clock), e.g. 2026-12-07T12:00:00Z")
    parser.add_argument("--device", help="device_id (default: THING_NAME of node.env)")
    parser.add_argument("--zone", help="zone (default: ZONE of node.env)")
    parser.add_argument("--dry-run", action="store_true", help="write the manifest, publish nothing")
    args = parser.parse_args(argv)

    if not (args.dry_run or args.broker):
        parser.error("--broker is required unless --dry-run")

    # Build every message first: nothing is published if one breaks the contract
    try:
        node = node_from_config(args, contract.load_validators())
        plan, extra = build_plan(args)
        manifest = node.manifest(plan, str(uuid.uuid4()), extra)
    except (ConfigError, contract.ContractError, ValueError) as exc:
        logger.error("%s", exc)
        return 1

    # Publish hour by hour, oldest first: the valve events before the readings they explain
    if not args.dry_run:
        broker = LocalBroker(args.broker, f"{node.device_id}-synthetic")
        try:
            for level in manifest["levels"]:
                for event in level["events"]:
                    broker.publish(node.topic("events"), contract.encode(event, node.validators["events"]))
                for reading in level["readings"]:
                    broker.publish(node.topic("readings"), contract.encode(reading, node.validators["readings"]))
        finally:
            broker.close()

    # The manifest is written last, so it only exists when everything was acknowledged
    with open(args.manifest, "w") as fh:
        json.dump(manifest, fh, indent=2)

    readings = sum(len(lv["readings"]) for lv in manifest["levels"])
    events = sum(len(lv["events"]) for lv in manifest["levels"])
    logger.info("%s %s: %d readings and %d events over %d h for %s; manifest %s",
                "planned" if args.dry_run else "published", plan.kind, readings, events, plan.count,
                node.device_id, args.manifest)
    return 0


if __name__ == "__main__":
    sys.exit(main())

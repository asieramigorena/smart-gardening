"""Node service: periodic readings with APScheduler and irrigation commands (--once, --dry-run)."""
import argparse
import logging
import signal
import subprocess
import sys
from datetime import datetime, timezone

from apscheduler.schedulers.blocking import BlockingScheduler

from . import contract, metrics, sensors
from .config import ConfigError, NodeConfig, load_config
from .irrigation import Irrigation
from .publisher import Publisher

logger = logging.getLogger(__name__)

# The service must not be restarted in a loop for a config error (see setup.sh)
EX_CONFIG = 78
JITTER_S = 60  # spread the nodes over a minute instead of all connecting at :00
MIN_VALID_YEAR = 2026


def check_clock(now=None):
    """Warn if NTP is not synchronized and refuse publishing if the clock year is invalid."""
    now = now or datetime.now(timezone.utc)
    try:
        res = subprocess.run(
            ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("could not check NTP sync (%s)", exc)
    else:
        if res.returncode != 0 or res.stdout.strip().lower() != "yes":
            logger.warning("system clock is not NTP-synchronized")
    if now.year < MIN_VALID_YEAR:
        logger.error(
            "system clock year is %s (< %s); refusing to publish reading",
            now.year,
            MIN_VALID_YEAR,
        )
        return False
    return True


def take_reading(
    device_id,
    zone,
    adc_address=sensors.DEFAULT_ADC_ADDRESS,
    soil_raw_dry=None,
    soil_raw_wet=None,
    soil_bed_volume_m3=None,
    soil_theta_dry=0.0,
    soil_theta_wet=1.0,
):
    errors = {}
    values = sensors.read_all(errors, adc_address=adc_address)
    for fields, error in errors.items():
        logger.warning("sensor %s failed: %s", fields, error)
    return contract.build_reading(
        device_id, zone, datetime.now(timezone.utc), values,
        soil_raw_dry=soil_raw_dry, soil_raw_wet=soil_raw_wet, soil_bed_volume_m3=soil_bed_volume_m3,
        soil_theta_dry=soil_theta_dry, soil_theta_wet=soil_theta_wet,
    )


def publish_reading(publisher, validator):
    if not check_clock():
        return False
    cfg = publisher.cfg
    body = take_reading(
        cfg.thing_name, cfg.zone, adc_address=cfg.adc_address,
        soil_raw_dry=cfg.soil_raw_dry, soil_raw_wet=cfg.soil_raw_wet,
        soil_bed_volume_m3=cfg.soil_bed_volume_m3,
        soil_theta_dry=cfg.soil_theta_dry, soil_theta_wet=cfg.soil_theta_wet,
    )
    try:
        payload = contract.encode(body, validator)
    except contract.ContractError as exc:  # rule 7: never send a message that breaks the contract
        logger.error("reading not sent, it breaks the contract: %s", exc)
        return False
    if publisher.send(payload):
        logger.info("sent %s %s", cfg.topic, payload.decode())
        return True
    return False


def publish_metrics(publisher, validator):
    if not check_clock():
        return False
    errors = {}
    sample = metrics.collect(errors=errors)
    for name, error in errors.items():
        logger.warning("metric %s failed: %s", name, error)
    body = contract.build_metrics(publisher.cfg.thing_name, datetime.now(timezone.utc), sample)
    try:
        payload = contract.encode(body, validator)
    except contract.ContractError as exc:
        logger.error("metrics not sent, they break the contract: %s", exc)
        return False
    return publisher.publish_metrics(payload)


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="publish one reading and exit")
    mode.add_argument("--dry-run", action="store_true", help="print one reading, no network")
    args = parser.parse_args()

    try:
        validators = contract.load_validators()
        validator = validators["readings"]
        cfg = load_config()
    except (contract.ContractError, ConfigError) as exc:
        if not (args.dry_run and isinstance(exc, ConfigError)):
            logger.error("%s", exc)
            return EX_CONFIG
        cfg = None

    if args.dry_run:
        device_id, zone = (cfg.thing_name, cfg.zone) if cfg else ("unprovisioned", "unprovisioned")
        adc_address = cfg.adc_address if cfg else sensors.DEFAULT_ADC_ADDRESS
        soil_raw_dry = cfg.soil_raw_dry if cfg else NodeConfig.soil_raw_dry
        soil_raw_wet = cfg.soil_raw_wet if cfg else NodeConfig.soil_raw_wet
        body = take_reading(
            device_id, zone, adc_address=adc_address,
            soil_raw_dry=soil_raw_dry, soil_raw_wet=soil_raw_wet,
            soil_bed_volume_m3=cfg.soil_bed_volume_m3 if cfg else NodeConfig.soil_bed_volume_m3,
            soil_theta_dry=cfg.soil_theta_dry if cfg else NodeConfig.soil_theta_dry,
            soil_theta_wet=cfg.soil_theta_wet if cfg else NodeConfig.soil_theta_wet,
        )
        print(f"topic: {cfg.topic if cfg else '(node not provisioned)'}")
        try:
            print(contract.encode(body, validator).decode())
            print("valid against docs/contracts/readings.schema.json")
        except contract.ContractError as exc:
            print(body)
            print(f"INVALID: {exc}", file=sys.stderr)
            return 1
        return 0

    if cfg.defaulted:
        logger.warning(
            "using default values for %s: soil_moisture (m3) is only a placeholder until they are measured",
            ", ".join(cfg.defaulted),
        )
    try:
        publisher = Publisher(cfg)
    except FileNotFoundError as exc:
        logger.error("%s", exc)
        return EX_CONFIG
    irrigation = None
    if not args.once:  # the service also executes commands; set before connecting so it subscribes
        try:
            irrigation = Irrigation(cfg.zone, sensors.Valve(), publisher.publish_event, validators)
            publisher.on_command = irrigation.handle
            logger.info("receiving irrigation commands on %s", cfg.commands_topic)
        except (ImportError, OSError) as exc:
            logger.error("valve unavailable, irrigation commands disabled: %s", exc)
    check_clock()
    publisher.start()

    if args.once:
        try:
            ok = publish_reading(publisher, validator)
            if not ok:
                logger.error("reading not delivered")
            return 0 if ok else 1
        finally:
            publisher.stop()

    scheduler = BlockingScheduler()
    scheduler.add_job(
        publish_reading, "interval", seconds=cfg.read_interval_s,
        args=[publisher, validator], jitter=min(JITTER_S, cfg.read_interval_s // 2),
        next_run_time=datetime.now(),  # also once at start (publisher.start() already waited for the connection)
        coalesce=True, misfire_grace_time=600, max_instances=1,
    )
    if cfg.metrics_interval_s:
        scheduler.add_job(
            publish_metrics, "interval", seconds=cfg.metrics_interval_s, args=[publisher, validators["metrics"]],
            next_run_time=datetime.now(), coalesce=True, misfire_grace_time=60, max_instances=1,
        )
        logger.info("publishing node metrics every %s s to %s", cfg.metrics_interval_s, cfg.metrics_topic)
    # systemd stops the service with SIGTERM: leave through a clean disconnect
    signal.signal(signal.SIGTERM, lambda *_: scheduler.shutdown(wait=False))
    logger.info("publishing every %s s to %s", cfg.read_interval_s, cfg.topic)
    try:
        scheduler.start()
    except KeyboardInterrupt:
        pass
    finally:
        if irrigation:
            irrigation.stop()  # close the valve and report irrigation_finished before leaving
        publisher.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Entry point: python -m decision [--once] [--dry-run]"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys

import boto3
import psycopg
from botocore.config import Config as BotoConfig

from . import logs
from .api import DecisionApi
from .commands import IotPublisher
from .config import Config, ConfigError
from .contract import Contract
from .service import DecisionService
from .store import Store
from .timeutil import Clock

log = logging.getLogger("decision")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m decision", description=__doc__)
    parser.add_argument("--once", action="store_true", help="run one cycle, wait for its schedules, then exit")
    parser.add_argument("--dry-run", action="store_true",
                        help="call the API and log everything, but write no decision and publish no command")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logs.setup(os.environ.get("LOG_LEVEL", "INFO"))
    try:
        config = Config.from_env(dry_run=args.dry_run)
    except ConfigError as exc:
        log.error(str(exc))
        return 2

    publisher = None
    if not args.dry_run:
        # Credentials come from the EC2 instance role (IMDSv2); no keys anywhere.
        publisher = IotPublisher(boto3.client(
            "iot-data",
            region_name=config.region,
            endpoint_url=f"https://{config.iot_endpoint}",
            config=BotoConfig(retries={"mode": "standard"}, connect_timeout=10, read_timeout=10),
        ))

    clock = Clock()
    service = DecisionService(
        store=Store(lambda: psycopg.connect(config.database_url, autocommit=True, connect_timeout=10)),
        api=DecisionApi(config.api_url, config.api_timeout_s),
        contract=Contract(config.contracts_dir),
        publisher=publisher,
        clock=clock,
        interval_s=config.interval_s,
        dry_run=args.dry_run,
        health_file=config.health_file,
    )

    def stop(signum: int, _frame: object) -> None:
        if not clock.stopping:
            log.info("stop requested: no more commands will be published",
                     extra={"fields": {"signal": signal.Signals(signum).name}})
        clock.stop.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    service.run(once=args.once)
    return 0


if __name__ == "__main__":
    sys.exit(main())

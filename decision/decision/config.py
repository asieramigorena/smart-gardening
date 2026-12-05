"""Settings, all from environment variables (set by infra/server/docker-compose.yml)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    database_url: str
    api_url: str
    iot_endpoint: str | None
    region: str | None
    interval_s: float
    contracts_dir: Path
    health_file: Path
    api_timeout_s: float = 30.0

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ, *, dry_run: bool = False) -> "Config":
        required = ["DATABASE_URL"]
        if not dry_run:  # a dry run never publishes, so it needs no IoT settings
            required += ["IOT_ENDPOINT", "AWS_REGION"]
        missing = [name for name in required if not env.get(name)]
        if missing:
            raise ConfigError(f"missing environment variables: {', '.join(missing)}")

        raw_interval = env.get("DECISION_INTERVAL_MIN") or "60"
        try:
            interval_min = float(raw_interval)
        except ValueError:
            interval_min = 0.0
        if not interval_min > 0:
            raise ConfigError(f"DECISION_INTERVAL_MIN must be a positive number of minutes, got {raw_interval!r}")

        return cls(
            database_url=env["DATABASE_URL"],
            api_url=(env.get("DECISION_API_URL") or "http://decision-api:8080").rstrip("/"),
            iot_endpoint=env.get("IOT_ENDPOINT") or None,
            region=env.get("AWS_REGION") or None,
            interval_s=interval_min * 60,
            contracts_dir=Path(env.get("CONTRACTS_DIR", "/app/contracts")),
            health_file=Path(env.get("HEALTH_FILE", "/tmp/decision-heartbeat")),
        )

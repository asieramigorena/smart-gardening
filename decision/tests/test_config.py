"""Settings from the environment, and the health check."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from decision import health
from decision.config import Config, ConfigError

ENV = {
    "DATABASE_URL": "postgresql://app:secret@postgres:5432/smart_gardening",
    "IOT_ENDPOINT": "example-ats.iot.eu-south-2.amazonaws.com",
    "AWS_REGION": "eu-south-2",
}


class ConfigTest(unittest.TestCase):
    def test_defaults(self):
        config = Config.from_env(ENV)
        self.assertEqual(config.api_url, "http://decision-api:8080")
        self.assertEqual(config.interval_s, 3600)
        self.assertEqual(config.contracts_dir, Path("/app/contracts"))

    def test_interval_and_url(self):
        config = Config.from_env({**ENV, "DECISION_INTERVAL_MIN": "15", "DECISION_API_URL": "http://localhost:8080/"})
        self.assertEqual(config.interval_s, 900)
        self.assertEqual(config.api_url, "http://localhost:8080")

    def test_bad_interval(self):
        for value in ("0", "-5", "hourly"):
            with self.assertRaises(ConfigError):
                Config.from_env({**ENV, "DECISION_INTERVAL_MIN": value})

    def test_missing_variables(self):
        with self.assertRaisesRegex(ConfigError, "IOT_ENDPOINT, AWS_REGION"):
            Config.from_env({"DATABASE_URL": ENV["DATABASE_URL"]})

    def test_dry_run_needs_no_iot_settings(self):
        config = Config.from_env({"DATABASE_URL": ENV["DATABASE_URL"]}, dry_run=True)
        self.assertIsNone(config.iot_endpoint)


class HealthTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "heartbeat"

    def check(self) -> int:
        with mock.patch.dict(os.environ, {"HEALTH_FILE": str(self.path)}), mock.patch("builtins.print"):
            return health.main()

    def test_no_heartbeat(self):
        self.assertEqual(self.check(), 1)

    def test_fresh_heartbeat(self):
        self.path.touch()
        self.assertEqual(self.check(), 0)

    def test_old_heartbeat(self):
        self.path.touch()
        old = time.time() - health.MAX_AGE_S - 1
        os.utime(self.path, (old, old))
        self.assertEqual(self.check(), 1)


if __name__ == "__main__":
    unittest.main()

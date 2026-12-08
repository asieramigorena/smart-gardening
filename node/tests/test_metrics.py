"""Node health metrics, from fake /proc and /sys files."""
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from gardening_node import contract, metrics
from gardening_node.config import ConfigError, load_config
from gardening_node.publisher import Publisher

VALIDATOR = contract.load_validators()["metrics"]
ENV = "IOT_ENDPOINT=x\nTHING_NAME=pi-01\nZONE=bed-1\n"


def fake_root(directory, stat="cpu 100 0 100 700 100 0 0 0 0 0\n"):
    root = Path(directory)
    for path, text in {
        "proc/stat": stat,
        "proc/meminfo": "MemTotal:        8256512 kB\nMemFree:          100 kB\nMemAvailable:    7587840 kB\n",
        "proc/loadavg": "0.42 0.30 0.20 1/200 1234\n",
        "proc/uptime": "86400.55 300000.00\n",
        "sys/class/thermal/thermal_zone0/temp": "48312\n",
    }.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    return root


class CollectTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = fake_root(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _later(self, _seconds):  # 300 more busy jiffies out of 400: idle and iowait are not busy
        (self.root / "proc/stat").write_text("cpu 300 0 200 750 150 0 0 0 0 0\n")

    def test_values_are_converted_to_the_contract_units(self):
        sample = metrics.collect(self.root, sleep=self._later)
        self.assertEqual(sample["cpu_temp"], 48.3)
        self.assertEqual(sample["cpu_usage"], 75.0)
        self.assertEqual((sample["mem_total_mb"], sample["mem_available_mb"]), (8063, 7410))
        self.assertEqual((sample["load_1m"], sample["uptime_s"]), (0.42, 86400))
        body = contract.build_metrics("pi-01", datetime(2026, 12, 8, tzinfo=timezone.utc), sample)
        contract.encode(body, VALIDATOR)

    def test_an_unreadable_value_is_null_and_the_rest_are_kept(self):
        (self.root / "sys/class/thermal/thermal_zone0/temp").unlink()
        errors = {}
        sample = metrics.collect(self.root, errors, sleep=self._later)
        self.assertIsNone(sample["cpu_temp"])
        self.assertIn("cpu_temp", errors)
        self.assertEqual(sample["uptime_s"], 86400)
        contract.encode(contract.build_metrics("pi-01", datetime.now(timezone.utc), sample), VALIDATOR)


class ConfigTest(unittest.TestCase):
    def _load(self, extra=""):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "node.env").write_text(ENV + extra)
            return load_config(tmp, environ={})

    def test_metrics_are_off_unless_enabled(self):
        self.assertEqual(self._load().metrics_interval_s, 0)
        self.assertEqual(self._load("METRICS_INTERVAL_S=60\n").metrics_interval_s, 60)

    def test_too_frequent_or_invalid_interval_is_rejected(self):
        for value in ("5", "-1", "often"):
            with self.subTest(value=value), self.assertRaises(ConfigError):
                self._load(f"METRICS_INTERVAL_S={value}\n")


class PublishTest(unittest.TestCase):
    def test_metrics_are_not_queued_while_offline(self):
        publisher = Publisher.__new__(Publisher)
        publisher._connected = mock.Mock(is_set=mock.Mock(return_value=False))
        publisher.client = mock.Mock()
        self.assertFalse(publisher.publish_metrics(b"{}"))
        publisher.client.publish.assert_not_called()


if __name__ == "__main__":
    unittest.main()

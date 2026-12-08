"""Metrics messages: parsed as the IoT rule delivers them, and the contract still applies."""
import unittest

from ingest.messages import METRIC_FIELDS, InvalidMessage, Metrics, parse

from .helpers import CONTRACT, enrich


def body(**overrides):
    payload = {"schema_version": 1, "device_id": "spoofed", "ts": "2026-12-08T10:15:00Z",
               "cpu_temp": 48.3, "mem_available_mb": 7410, **overrides}
    return enrich(payload, "metrics")  # the rule takes device_id from the topic


class ParseMetricsTest(unittest.TestCase):
    def test_values_not_sent_become_null_columns(self):
        message = parse(body(), CONTRACT)
        self.assertIsInstance(message, Metrics)
        self.assertEqual(message.device_id, "pi-01")
        self.assertEqual(set(message.values), set(METRIC_FIELDS))
        self.assertEqual(message.values["cpu_temp"], 48.3)
        self.assertIsNone(message.values["disk_used_pct"])

    def test_metrics_breaking_the_contract_are_rejected(self):
        with self.assertRaises(InvalidMessage):
            parse(body(cpu_usage=130), CONTRACT)


if __name__ == "__main__":
    unittest.main()

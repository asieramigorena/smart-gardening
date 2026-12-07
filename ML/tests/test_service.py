"""
test_service.py
The decision API: request → decision for each rule, the error statuses, and the HTTP server.
Weather comes from a fake source, so the tests need no network and always give the same answer.

    .venv/bin/python -m unittest discover -s ML/tests -k Service

Written by Diego Revilla on 04-12-2026
Copyright University of Deusto
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from garden import Garden  # noqa: E402
from service import Contract, ContractError, DecisionServer, DecisionService, Devices, WeatherCache  # noqa: E402
from service import api  # noqa: E402
from service.site import ReloadingFile  # noqa: E402

NOW = pd.Timestamp("2026-12-04T12:00:00Z")
CALIBRATION = """schema_version = 1
[devices.pi-01]
zone = "bed-1"
raw_dry = 0
raw_wet = 100
theta_dry = 0.05
theta_wet = 0.25
"""


class FakeWeather:
    """Mild weather three days either side of NOW, with rain from 6 h ahead if asked; or no answer at all."""

    def __init__(self, available: bool = True, rain_mm_h: float = 0.0) -> None:
        self.available, self.rain_mm_h = available, rain_mm_h

    def live(self, lat, lon, past_days=3, forecast_days=3) -> pd.DataFrame:

        if not self.available:
            raise ConnectionError("no network in tests")

        index = pd.date_range(NOW - pd.Timedelta(days=past_days), NOW + pd.Timedelta(days=forecast_days), freq="h")

        later = index > NOW + pd.Timedelta(hours=6)

        return pd.DataFrame({"precipitation": np.where(later, self.rain_mm_h, 0.0),
                             "precipitation_probability": np.where(later & (self.rain_mm_h > 0), 90.0, 10.0),
                             "et0_fao_evapotranspiration": 0.08, "temperature_2m": 9.0}, index=index)


def utc(t: pd.Timestamp) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def request(level, *, hours: int = 72, air_temp: float | None = 12.0, openings=(), zone: str = "bed-1",
            device: str = "pi-01", seed: int = 0) -> dict:
    """readings every 5 min with a little noise; level(age_h) gives the raw count, None for a dead probe"""
    rng = np.random.default_rng(seed)
    readings = []

    for i in range(hours * 12):
        age_h = i / 12
        raw = level(age_h) if callable(level) else level
        readings.append({"ts": utc(NOW - pd.Timedelta(minutes=5 * i)),
                         "soil_moisture_raw": None if raw is None else int(raw + rng.integers(-2, 3)),
                         "air_temp": air_temp, "light": 40.0})

    return {"schema_version": 1, "zone": zone, "device_id": device, "decide_at": utc(NOW), "readings": readings,
            "valve_openings": [{"started_at": utc(NOW - pd.Timedelta(hours=h)), "duration_s": d} for h, d in openings]}


class ServiceBase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "devices.toml"
        path.write_text(CALIBRATION)
        self.devices = Devices(path)
        self.service = self.make(FakeWeather())

    def make(self, source: FakeWeather) -> DecisionService:
        return DecisionService(weather=WeatherCache(source), devices=self.devices)


class SiteConfigTest(unittest.TestCase):
    """garden.toml and devices.toml live outside the image and are reloaded when they change."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "devices.toml"
        self.path.write_text(CALIBRATION)

    def rewrite(self, text: str) -> None:
        stamp = self.path.stat().st_mtime_ns
        self.path.write_text(text)
        os.utime(self.path, ns=(stamp + 10**9, stamp + 10**9))  # a new modification time, even on coarse clocks

    def test_a_changed_file_is_reloaded(self):
        source = ReloadingFile(self.path, Devices)
        self.assertIsNone(source.get().get("pi-02"))
        self.rewrite(CALIBRATION + CALIBRATION.split("\n", 1)[1].replace("pi-01", "pi-02"))
        self.assertIsNotNone(source.get().get("pi-02"))

    def test_new_content_is_seen_even_when_the_modification_time_lags(self):
        source = ReloadingFile(self.path, Devices)
        st = self.path.stat()
        self.path.write_text(CALIBRATION.replace("pi-01", "pi-02"))
        os.utime(self.path, ns=(st.st_atime_ns, st.st_mtime_ns))  # as a shared folder may report it
        self.assertIsNotNone(source.get().get("pi-02"))

    def test_an_unchanged_file_is_not_parsed_again(self):
        source = ReloadingFile(self.path, Devices)
        with mock.patch.object(source, "load") as load:
            source.get()
        load.assert_not_called()

    def test_a_broken_edit_keeps_the_last_good_version(self):
        source = ReloadingFile(self.path, Devices)
        with self.assertLogs("decision-api.site", "ERROR"):
            self.rewrite("schema_version = 1\n[devices.pi-01\n")  # invalid TOML
            self.assertIsNotNone(source.get().get("pi-01"))

    def test_a_missing_file_at_start_is_an_error(self):
        with self.assertRaises(OSError):
            ReloadingFile(self.path.with_name("absent.toml"), Devices)

    def test_the_service_sees_a_new_device_without_restarting(self):
        garden = Path(__file__).resolve().parents[2] / "garden.toml"
        service = DecisionService(weather=WeatherCache(FakeWeather()))
        service.devices_source = ReloadingFile(self.path, Devices)
        service.garden_source = ReloadingFile(garden, Garden.load)
        with self.assertRaises(ContractError):
            service.decide(request(68, device="pi-02"))
        self.rewrite(CALIBRATION.replace("pi-01", "pi-02"))
        self.assertEqual(service.decide(request(68, device="pi-02"))["device_id"], "pi-02")

    def test_every_configured_device_has_an_irrigated_zone(self):
        """the repository's garden.toml and devices.toml load and fit together (run on every edit)"""
        garden, devices = Garden.load(), Devices()
        for device, calibration in devices.calibrations.items():
            with self.subTest(device=device):
                self.assertIn(calibration.zone, garden, f"{device}'s zone is not in garden.toml")
                self.assertIsNotNone(garden[calibration.zone].irrigation, f"{calibration.zone} has no irrigation")

    def test_the_folder_comes_from_ml_site_config_dir(self):
        code = "import sys; sys.path.insert(0, 'ML/src'); from core import Paths; print(Paths.GARDEN_CONFIG)"
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                             cwd=Path(__file__).resolve().parents[2], env={**os.environ, "ML_SITE_CONFIG_DIR": "/config"})
        self.assertEqual(out.stdout.strip(), "/config/garden.toml")


class DecisionTest(ServiceBase):
    def test_refill_below_the_band_is_split_into_command_sized_openings(self):
        r = self.service.decide(request(68))
        self.assertEqual(r["rule"], "refill")
        self.assertTrue(r["irrigate"])
        self.assertTrue(all(1 <= o["duration_s"] <= 900 for o in r["schedule"]))
        self.assertEqual(sum(o["duration_s"] for o in r["schedule"]), r["valve_s"])
        self.assertEqual(r["schedule"][0]["start_at"], utc(NOW))
        self.assertAlmostEqual(r["water_l"], r["valve_s"] / 3600 * 30.0, places=1)

    def test_wet_bed_holds(self):
        r = self.service.decide(request(95))
        self.assertEqual((r["rule"], r["irrigate"], r["schedule"]), ("no need", False, []))

    def test_rain_that_covers_the_dose_holds(self):
        r = self.make(FakeWeather(rain_mm_h=2.0)).decide(request(68))
        self.assertEqual(r["rule"], "rain expected")
        self.assertIn("rain", r["reason"])

    def test_frost_guard_holds_whatever_the_moisture(self):
        r = self.service.decide(request(30, air_temp=1.0))
        self.assertEqual(r["rule"], "frost guard")
        self.assertEqual(r["diagnostics"]["air_temp_c"], 1.0)

    def test_recent_opening_holds(self):
        self.assertEqual(self.service.decide(request(60, openings=[(3, 600)]))["rule"], "recently irrigated")

    def test_dead_probe_holds_then_doses_blind_after_48_h(self):
        short = self.service.decide(request(lambda age: None if age < 12 else 50))
        self.assertEqual(short["rule"], "sensor fault")
        self.assertIn("probe_fault", [w["code"] for w in short["warnings"]])
        long = self.service.decide(request(lambda age: None if age < 60 else 50))
        self.assertEqual(long["rule"], "blind dose")

    def test_without_forecast_it_still_decides(self):
        r = self.make(FakeWeather(available=False)).decide(request(68))
        self.assertIsNone(r["diagnostics"]["forecast"])
        self.assertEqual(r["diagnostics"]["predictions"], [])
        self.assertIn("forecast_unavailable", [w["code"] for w in r["warnings"]])
        self.assertEqual(r["rule"], "refill")

    def test_warnings_for_a_short_window_and_no_temperature(self):
        codes = [w["code"] for w in self.service.decide(request(68, hours=6, air_temp=None))["warnings"]]
        self.assertIn("short_window", codes)
        self.assertIn("air_temp_unavailable", codes)
        self.assertIn("no_valve_openings", codes)

    def test_unused_inputs_are_reported(self):
        self.assertEqual(self.service.decide(request(68))["model"]["ignored_inputs"], ["light"])

    def test_same_request_same_decision(self):
        body = request(68)
        self.assertEqual(self.service.decide(body), self.service.decide(body))


class ErrorTest(ServiceBase):
    def status(self, body) -> int:
        with self.assertRaises(ContractError) as caught:
            self.service.decide(body)
        return caught.exception.status

    def test_statuses(self):
        outside = request(68, hours=2)
        outside["readings"].append({"ts": utc(NOW - pd.Timedelta(hours=80)), "soil_moisture_raw": 60})
        broken = request(68, hours=2)
        broken["readings"][0]["soil_moisture_raw"] = 5000
        self.assertEqual(self.status(broken), 400)
        self.assertEqual(self.status(request(68, hours=2, zone="nowhere")), 404)
        self.assertEqual(self.status(request(68, hours=2, device="pi-99")), 404)
        self.assertEqual(self.status(request(68, hours=2, zone="bilbao_lettuce")), 422)
        self.assertEqual(self.status(outside), 422)

    def test_contract_examples_are_accepted(self):
        contract = Contract()
        for path in sorted((contract.directory / "examples" / "valid").glob("decision_request-*.json")):
            contract.check_request(json.loads(path.read_text()))


class HttpTest(ServiceBase):
    def setUp(self):
        super().setUp()
        self.server = DecisionServer("127.0.0.1", 0, self.service)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def call(self, method: str, path: str, body: bytes | None = None, content_type: str = "application/json"):
        req = urllib.request.Request(self.base + path, data=body, method=method, headers={"Content-Type": content_type})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.headers.get("Content-Type"), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers.get("Content-Type"), exc.read()

    def test_decision_round_trip(self):
        status, kind, body = self.call("POST", "/v1/decisions", json.dumps(request(68)).encode())
        self.assertEqual(status, 200)
        self.assertTrue(kind.startswith("application/json"))
        self.assertEqual(json.loads(body)["rule"], "refill")

    def test_errors_are_problem_json(self):
        status, kind, body = self.call("POST", "/v1/decisions", b"{not json")
        self.assertEqual((status, kind.split(";")[0]), (400, "application/problem+json"))
        self.assertEqual(json.loads(body)["status"], 400)
        self.assertEqual(self.call("POST", "/v1/decisions", b"{}", "text/plain")[0], 415)
        self.assertEqual(self.call("POST", "/v1/decisions", b" " * 300_000)[0], 413)
        self.assertEqual(self.call("GET", "/v1/nothing")[0], 404)

    def test_health_and_openapi(self):
        status, _, body = self.call("GET", "/healthz")
        self.assertEqual((status, json.loads(body)["status"]), (200, "ok"))
        status, kind, body = self.call("GET", "/v1/openapi.yaml")
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(b"openapi: 3.1.0"))


class MainTest(ServiceBase):
    """The container's start-up path (python -m service): builds the server, logs, serves, closes."""

    def test_main_starts_logs_and_closes_the_server(self):
        service, started = self.service, []

        class OneShotServer(DecisionServer):
            """The real server on the test's service; serve_forever returns at once instead of blocking."""

            def __init__(self, host: str, port: int) -> None:
                super().__init__(host, port, service)

            def serve_forever(self, poll_interval: float = 0.5) -> None:
                started.append(self)

        env = {"API_HOST": "127.0.0.1", "API_PORT": "0", "LOG_LEVEL": "INFO"}

        with mock.patch.dict("os.environ", env), mock.patch.object(api, "DecisionServer", OneShotServer), \
                mock.patch.object(api.signal, "signal"), mock.patch.object(api.logging, "basicConfig"), \
                self.assertLogs("decision-api", "INFO") as logs:
            api.main()

        self.assertEqual(len(started), 1)
        self.assertIn(f"decision API {service.version} listening on 127.0.0.1:0", logs.output[0])
        self.assertEqual(started[0].socket.fileno(), -1)  # server_close ran


if __name__ == "__main__":
    unittest.main()

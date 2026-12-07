"""
decisions.py
One decision of the API: the request becomes the controller's Observation, the behavior tree decides,
and the answer is shaped as docs/contracts/decision_response.schema.json.

Written by Diego Revilla on 04-12-2026
Copyright University of Deusto
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from http import HTTPStatus

import numpy as np
import pandas as pd

from control import (Blackboard, BucketForecaster, ControllerSettings, Decision, IrrigationController, Observation,
                     Rule)
from core import Metadata, Paths
from garden import DEFAULT_CONFIG, Garden, Zone

from .contract import Contract, ContractError
from .devices import Devices, ProbeCalibration
from .history import NodeHistory
from .site import Fixed, ReloadingFile
from .weather import WeatherCache, WeatherWindow


@dataclass(frozen=True, slots=True)
class Context:
    """Everything one decision was based on, for the answer."""

    zone: Zone
    history: NodeHistory
    weather: WeatherWindow | None
    obs: Observation
    bb: Blackboard
    decision: Decision


class DecisionService:
    """Stateless: every answer depends only on the request, the configuration and the forecast."""

    FORECASTER = "bucket"

    def __init__(self, contract: Contract | None = None, weather: WeatherCache | None = None,
                 garden: Garden | None = None, devices: Devices | None = None,
                 settings: ControllerSettings | None = None) -> None:
        self.meta = Metadata.load(__file__, "service")
        self.contract = contract or Contract()
        self.weather = weather or WeatherCache()
        # given objects stay fixed; otherwise the files are reloaded when they change
        self.garden_source = Fixed(garden) if garden else ReloadingFile(DEFAULT_CONFIG, Garden.load)
        self.devices_source = Fixed(devices) if devices else ReloadingFile(Paths.DEVICES_CONFIG, Devices)
        self.settings = settings or ControllerSettings()
        self.version = f"decision-{self.meta['version']}+{self.FORECASTER}"

    @property
    def garden(self) -> Garden:
        return self.garden_source.get()

    @property
    def devices(self) -> Devices:
        return self.devices_source.get()

    def _zone_and_calibration(self, request: dict) -> tuple[Zone, ProbeCalibration]:
        """the configured zone and the device's calibration; 404 / 422 when they do not fit"""
        garden, devices = self.garden, self.devices
        calibration = devices.get(request["device_id"])

        # the zone must be configured with a valve
        if request["zone"] not in garden or garden[request["zone"]].irrigation is None:
            raise ContractError(HTTPStatus.NOT_FOUND, "Unknown zone", f"zone {request['zone']!r} has no irrigation configuration")

        if calibration is None:
            raise ContractError(HTTPStatus.NOT_FOUND, "Uncalibrated device",
                                f"device {request['device_id']!r} has no probe calibration in devices.toml")

        # a device measures only the zone it is installed in
        if calibration.zone != request["zone"]:
            raise ContractError(HTTPStatus.UNPROCESSABLE_ENTITY, "Device in another zone",
                                f"device {request['device_id']!r} belongs to zone {calibration.zone!r}")

        return garden[request["zone"]], calibration

    def _observation(self, zone: Zone, history: NodeHistory, weather: WeatherWindow | None) -> Observation:
        """what the controller knows at decide_at"""
        t = history.decide_at.floor("h")
        times = pd.DatetimeIndex([history.decide_at])
        kc, zr = float(zone.crop_coefficient(times)[0]), float(zone.root_depth_m(times)[0])
        theta = history.theta_now
        predictions, rain_24h, probability, etc_24h, rain_1h, blind = {}, 0.0, None, None, 0.0, None

        # forecast windows, when the forecast reaches past decide_at
        if weather is not None:
            rain = {h: weather.total(WeatherWindow.RAIN, t, h) for h in self.meta["horizons_h"]}
            et0 = {h: weather.total(WeatherWindow.ET0, t, h) for h in self.meta["horizons_h"]}
            rain_24h = rain[24] if np.isfinite(rain[24]) else 0.0
            probability = weather.maximum(WeatherWindow.PROBABILITY, t, 24)
            etc_24h = kc * et0[24] if np.isfinite(et0[24]) else None
            rain_1h = weather.last_hour(WeatherWindow.RAIN, t)

            # predictions need a usable θ
            if theta is not None:
                predictions = BucketForecaster(zone.soil).predict(theta, kc, zr, rain, et0)

        # without θ, the deficit is the last good one plus the water balance since then
        if theta is None and history.last_good is not None and weather is not None:
            good_at, good_theta = history.last_good
            past_et0 = weather.between(WeatherWindow.ET0, good_at, t)
            past_rain = weather.between(WeatherWindow.RAIN, good_at, t)
            deficit = 1000.0 * max(zone.soil.theta_fc - good_theta, 0.0) * zr
            blind = max(deficit + kc * float(past_et0.sum()) - float(past_rain.sum()) - history.irrigation_mm_since(good_at), 0.0)

        return Observation(
            time=history.decide_at, theta_rz=theta, probe_flags={history.probe.label: history.probe_flag},
            theta_rz_change_1h=history.theta_change_1h, rain_last_1h_mm=rain_1h,
            hours_since_irrigation=history.hours_since_irrigation, predictions=predictions,
            rain_next_24h_mm=rain_24h, rain_prob_max_24h=probability, etc_next_24h_mm=etc_24h,
            hours_since_good_reading=history.hours_since_good_reading, blind_deficit_mm=blind,
            air_temp_c=history.air_temp_c)

    def decide(self, request: dict) -> dict:
        """the decision for a validated request, as a contract response"""
        self.contract.check_request(request)
        zone, calibration = self._zone_and_calibration(request)
        history = NodeHistory(request, zone, calibration)
        weather = self.weather.get(zone.location.latitude, zone.location.longitude)

        # a forecast that does not cover the next 24 h is no forecast
        if weather is not None and not np.isfinite(weather.total(WeatherWindow.RAIN, history.decide_at.floor("h"), 24)):
            weather = None

        obs = self._observation(zone, history, weather)
        controller = IrrigationController(zone, self.settings)
        context = Context(zone, history, weather, obs, controller.blackboard(obs), controller.decide(obs))
        response = self._response(request, context)
        self.contract.check_response(response)

        return response

    def _schedule(self, context: Context) -> list[dict]:
        decide_at = context.history.decide_at

        return [{"start_at": Contract.format_utc(decide_at + pd.Timedelta(seconds=c.start_s)), "duration_s": int(c.duration_s)}
                for c in context.decision.commands]

    def _reason(self, context: Context, water_l: float, openings: int) -> str:
        obs, bb, zone, s = context.obs, context.bb, context.zone, self.settings
        probability = "no probability given" if obs.rain_prob_max_24h is None else f"up to {obs.rain_prob_max_24h:.0f} %"
        values = {
            "hours_since_good": obs.hours_since_good_reading, "water_l": water_l, "openings": openings,
            "air_temp": obs.air_temp_c if obs.air_temp_c is not None else math.nan, "frost_c": s.frost_guard_c,
            "hours_since_irrigation": obs.hours_since_irrigation, "theta": obs.theta_rz if obs.theta_rz is not None else math.nan,
            "theta_wp": zone.soil.theta_wp, "theta_fc": zone.soil.theta_fc, "theta_refill": bb.theta_refill,
            "lookahead": s.lookahead_h, "rain": obs.rain_next_24h_mm, "probability": probability,
            "refill_pct": 100 * s.refill_fraction,
        }

        return self.meta["reasons"][context.decision.rule].format(**values)

    def _warnings(self, context: Context) -> list[dict]:
        history, obs, text = context.history, context.obs, self.meta["warnings"]
        found = []

        # each condition the caller should know about
        if context.weather is None:
            found.append(("forecast_unavailable", {}))
        if history.window_h < self.meta["full_window_h"]:
            found.append(("short_window", {"window_h": history.window_h}))
        if not history.openings:
            found.append(("no_valve_openings", {}))
        if history.probe_flag:
            found.append(("probe_fault", {"flags": ", ".join(history.flag_names)}))
        if history.newest_age_h > self.meta["stale_after_h"]:
            found.append(("stale_reading", {"age_h": history.newest_age_h}))
        if obs.air_temp_c is None:
            found.append(("air_temp_unavailable", {"max_age_h": self.meta["air_temp_max_age_h"]}))

        return [{"code": code, "message": text[code].format(**values)} for code, values in found]

    def _response(self, request: dict, context: Context) -> dict:
        zone, obs, bb, history, weather = context.zone, context.obs, context.bb, context.history, context.weather
        schedule = self._schedule(context)
        valve_s = sum(o["duration_s"] for o in schedule)
        water_l = round(valve_s / 3600.0 * zone.irrigation.flow_l_h, 2)
        forecast = None

        # the forecast actually used
        if weather is not None:
            forecast = {"issued_at": Contract.format_utc(weather.fetched_at), "rain_next_24h_mm": round(obs.rain_next_24h_mm, 2),
                        "rain_prob_max_24h": obs.rain_prob_max_24h,
                        "et0_next_24h_mm": round(weather.total(WeatherWindow.ET0, history.decide_at.floor("h"), 24), 2)}

        return {
            "schema_version": 1, "zone": request["zone"], "device_id": request["device_id"],
            "decided_at": request["decide_at"],
            "valid_until": Contract.format_utc(history.decide_at + pd.Timedelta(hours=self.meta["valid_for_h"])),
            "irrigate": bool(schedule), "rule": str(context.decision.rule if context.decision.rule != Rule.NONE else Rule.NO_NEED),
            "reason": self._reason(context, water_l, len(schedule)),
            "valve_s": valve_s, "water_l": water_l, "schedule": schedule,
            "diagnostics": {
                "theta_rz": None if obs.theta_rz is None else round(obs.theta_rz, 4),
                "theta_refill": round(bb.theta_refill, 4), "theta_fc": zone.soil.theta_fc, "theta_wp": zone.soil.theta_wp,
                "probe_ok": not bb.sensors_unhealthy(), "air_temp_c": obs.air_temp_c,
                "hours_since_good_reading": round(obs.hours_since_good_reading, 2),
                "hours_since_irrigation": None if math.isinf(obs.hours_since_irrigation) else round(obs.hours_since_irrigation, 2),
                "forecast": forecast,
                "predictions": [{"horizon_h": h, "q10": round(q.q10, 4), "q50": round(q.q50, 4)} for h, q in sorted(obs.predictions.items())],
                "trace": [{"node": name, "status": status} for name, status in context.decision.trace],
            },
            "model": {"version": self.version, "forecaster": self.FORECASTER, "lookahead_h": self.settings.lookahead_h,
                      "ignored_inputs": history.ignored_inputs(self.meta["ignorable_inputs"])},
            "warnings": self._warnings(context),
        }

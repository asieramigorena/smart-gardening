"""
simulation.py
Season replay: runs a controller hour by hour against a simulated bed driven
by recorded weather, so controllers can be compared on the README metrics
(time in band, safety floor, water used) where no irrigated record exists.

    weather = WeatherReplay.from_table(table, "precip_mm", "om_et0_fao_evapotranspiration", start, end)
    run = SeasonReplay(zone, weather).run(IrrigationController(zone))
    run.metrics["time_in_band"], run.frame

What each side sees (handbook §10, "keep a strict wall"):

    bed (hidden)      true θ, observed rain and ET₀ of the current hour
    controller        a noisy probe reading (None during an outage), past
                      observed weather, forecasts as issued, its own valve log

The bed is a one-bucket FAO-56 model: inflow above the soil's intake rate
runs off, ETa = Ks · Kc · ET₀ with Ks falling linearly from RAW to TAW, and
water above θ_FC drains with time constant τ (48 h, as in
`WaterBalanceFeatures`). The forecaster (`BucketForecaster`) is the same bucket
fed with forecast rain and ET₀, so its errors are forecast errors plus the
probe's noise.

Written by Diego Revilla on 27-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from garden import DataError, ValidationError, Zone
from training.forecast import ForecastView

from .controller import Controller, Observation, Quantiles
from .forecaster import DEFAULT_Q10_OFFSETS, BucketForecaster

HORIZONS: tuple[int, ...] = (6, 24, 48)


@dataclass(frozen=True, slots=True, kw_only=True)
class SimulationSettings:
    drainage_tau_h: float = 48.0
    sensor_noise: float = 0.003                     # m³/m³, one standard deviation (§9: 0.003–0.01)
    outages: tuple[tuple[str, str], ...] = ()       # (start, end) timestamps with no probe readings
    initial_theta: float | None = None              # θ_FC when None
    q10_offsets: Mapping[int, float] = field(default_factory=lambda: dict(DEFAULT_Q10_OFFSETS))
    seed: int = 0

    def __post_init__(self) -> None:
        if self.drainage_tau_h <= 0 or self.sensor_noise < 0:
            raise ValidationError("SimulationSettings", "τ must be positive and noise non-negative")
        if any(off > 0 for off in self.q10_offsets.values()):
            raise ValidationError("SimulationSettings", "10th-percentile offsets must be ≤ 0")


class WeatherReplay:
    """Observed weather for the bed and forecasts as issued for the controller,
    on one hourly index."""

    def __init__(self, index: pd.DatetimeIndex, rain: np.ndarray, et0: np.ndarray,
                 fc_rain: Mapping[int, np.ndarray], fc_et0: Mapping[int, np.ndarray], fc_prob_24h: np.ndarray | None):
        self.index, self.rain, self.et0 = index, rain, et0
        self.fc_rain, self.fc_et0, self.fc_prob_24h = fc_rain, fc_et0, fc_prob_24h

    @classmethod
    def from_table(cls, table: pd.DataFrame, rain_col: str, et0_col: str, start: str, end: str,
                   *, availability_lag_h: int = 0) -> WeatherReplay:
        """Forecast windows are computed on the whole table first, so the hours
        near `end` still see the forecasts issued for after it."""
        table = table.asfreq("h")
        view = ForecastView(table, availability_lag_h=availability_lag_h)
        fc_rain = {h: view.window("precipitation", h) for h in HORIZONS}
        fc_et0 = {h: view.window("et0_fao_evapotranspiration", h) for h in HORIZONS}
        fc_prob = view.window("precipitation_probability", 24, how="max") if "precipitation_probability" in view.leads else None
        part = table.loc[start:end]
        if part.empty:
            raise DataError(f"no weather between {start} and {end}")
        idx = part.index

        def clean(series: pd.Series) -> np.ndarray:   # gaps: no rain, no demand; persistent gaps are reported
            return series.reindex(idx).fillna(0.0).clip(lower=0).to_numpy(dtype=float)

        return cls(idx, clean(part[rain_col]), clean(part[et0_col]),
                   {h: clean(s) for h, s in fc_rain.items()}, {h: clean(s) for h, s in fc_et0.items()},
                   None if fc_prob is None else fc_prob.reindex(idx).to_numpy(dtype=float))


@dataclass(slots=True)
class SeasonRun:
    controller: str
    frame: pd.DataFrame          # one row per hour
    metrics: dict
    tree: dict                   # the controller's tree, from Node.describe()


class SeasonReplay:
    def __init__(self, zone: Zone, weather: WeatherReplay, settings: SimulationSettings | None = None):
        if zone.irrigation is None:
            raise ValidationError(f"Zone {zone.key!r}", "a replay needs an irrigation system")
        self.zone, self.weather, self.settings = zone, weather, settings or SimulationSettings()
        idx = weather.index
        self.kc = zone.crop_coefficient(idx)
        self.root_depth = zone.root_depth_m(idx)
        etc_day = self.kc * weather.fc_et0[24]
        self.theta_refill = zone.theta_refill(idx, etc_day)
        p = (zone.soil.theta_fc - self.theta_refill) / zone.soil.available_water
        self.taw = zone.soil.taw_mm(self.root_depth)
        self.raw = zone.soil.raw_mm(self.root_depth, p)
        self.forecaster = BucketForecaster(zone.soil, self.settings.q10_offsets, self.settings.drainage_tau_h)
        self.outage = np.zeros(len(idx), dtype=bool)
        for a, b in self.settings.outages:
            self.outage |= (idx >= pd.Timestamp(a, tz="UTC")) & (idx <= pd.Timestamp(b, tz="UTC"))

    # ------------------------------------------------------------------ physics
    def bed_step(self, theta: float, t: int, irrigation_mm: float) -> tuple[float, dict]:
        """One hour of the hidden bed. Returns the new θ and the fluxes (mm)."""
        soil, zr = self.zone.soil, self.root_depth[t]
        inflow = self.weather.rain[t] + irrigation_mm
        runoff = max(0.0, inflow - soil.intake_rate_mm_h)
        depletion = 1000.0 * (soil.theta_fc - theta) * zr
        ks = 1.0 if depletion <= self.raw[t] else max(0.0, (self.taw[t] - depletion) / (self.taw[t] - self.raw[t]))
        eta = ks * self.kc[t] * self.weather.et0[t]
        theta = theta + (inflow - runoff - eta) / (1000.0 * zr)
        drainage = 0.0
        if theta > soil.theta_fc:
            excess = (theta - soil.theta_fc) * (1.0 - math.exp(-1.0 / self.settings.drainage_tau_h))
            theta, drainage = theta - excess, 1000.0 * excess * zr
        if theta > soil.theta_sat:
            runoff += 1000.0 * (theta - soil.theta_sat) * zr
            theta = soil.theta_sat
        return max(theta, 0.0), {"runoff": runoff, "eta": eta, "drainage": drainage, "ks": ks}

    def forecast(self, theta_obs: float, t: int) -> dict[int, Quantiles]:
        """The shared bucket forecaster, fed the probe reading and forecasts as issued."""
        w = self.weather
        return self.forecaster.predict(theta_obs, self.kc[t], self.root_depth[t],
                                       {h: w.fc_rain[h][t] for h in HORIZONS}, {h: w.fc_et0[h][t] for h in HORIZONS})

    # ------------------------------------------------------------------ loop
    def run(self, controller: Controller) -> SeasonRun:
        zone, w, s = self.zone, self.weather, self.settings
        rng = np.random.default_rng(s.seed)            # same noise for every controller
        n = len(w.index)
        theta = s.initial_theta if s.initial_theta is not None else zone.soil.theta_fc
        delivered_s = np.zeros(n + 48)                 # valve seconds per hour, pulses may spill ahead
        rows, last_open, last_obs, last_good_t, blind = [], None, None, None, 0.0
        net_mm_per_s = zone.irrigation.application_efficiency * zone.irrigation.flow_l_h / 3600.0 / zone.area_m2

        for t, time in enumerate(w.index):
            noise = rng.normal(0.0, s.sensor_noise)
            theta_obs = None if self.outage[t] else float(np.clip(theta + noise, 0.0, 1.0))
            if theta_obs is not None:
                last_good_t, blind = t, 1000.0 * max(zone.soil.theta_fc - theta_obs, 0.0) * self.root_depth[t]
            elif t > 0:   # blind water balance: past observed weather and the valve log, never the true θ
                blind += self.kc[t - 1] * w.et0[t - 1] - w.rain[t - 1] - delivered_s[t - 1] * net_mm_per_s
                blind = max(blind, 0.0)
            busy = delivered_s[t:].any()                # pulses still scheduled: the valve is committed
            decision = None
            if not busy:
                obs = Observation(
                    time=time, theta_rz=theta_obs,
                    probe_flags={p.label: (1 if theta_obs is None else 0) for p in zone.probes},
                    theta_rz_change_1h=None if theta_obs is None or last_obs is None else theta_obs - last_obs,
                    rain_last_1h_mm=w.rain[t - 1] if t else 0.0,
                    hours_since_irrigation=math.inf if last_open is None else float(t - last_open),
                    predictions={} if theta_obs is None else self.forecast(theta_obs, t),
                    rain_next_24h_mm=float(w.fc_rain[24][t]),
                    rain_prob_max_24h=None if w.fc_prob_24h is None or not np.isfinite(w.fc_prob_24h[t])
                    else float(w.fc_prob_24h[t]),
                    etc_next_24h_mm=float(self.kc[t] * w.fc_et0[24][t]),
                    hours_since_good_reading=0.0 if last_good_t is None else float(t - last_good_t),
                    blind_deficit_mm=blind if theta_obs is None else None)
                decision = controller.decide(obs)
                if decision.irrigate:
                    last_open = t
                    for pulse in decision.pulses:   # spread each pulse over the hours it covers
                        start, end = pulse.start_s, pulse.start_s + pulse.duration_s
                        while start < end:
                            hour = int(start // 3600)
                            step = min(end, (hour + 1) * 3600.0) - start
                            delivered_s[t + hour] += step
                            start += step
            irrigation_mm = delivered_s[t] * net_mm_per_s
            theta_before = theta
            theta, flux = self.bed_step(theta, t, irrigation_mm)
            last_obs = theta_obs
            rows.append({
                "time": time, "theta": theta_before, "theta_obs": theta_obs, "theta_next": theta,
                "theta_refill": float(self.theta_refill[t]), "rain_mm": w.rain[t], "et0_mm": w.et0[t],
                "fc_rain_24h_mm": float(w.fc_rain[24][t]), "valve_s": delivered_s[t],
                "litres": delivered_s[t] / 3600.0 * zone.irrigation.flow_l_h,
                "decided_s": decision.valve_s if decision else 0.0,
                "rule": decision.rule if decision else "valve busy",
                "trace": decision.trace if decision else (),
                "q10_24h": None if decision is None or theta_obs is None else self.forecast(theta_obs, t)[24].q10,
                "fault": theta_obs is None, **flux})
        frame = pd.DataFrame(rows).set_index("time")
        return SeasonRun(type(controller).__name__, frame, self.metrics(frame), controller.root.describe())

    # ------------------------------------------------------------------ scoring
    def metrics(self, f: pd.DataFrame) -> dict:
        """README success and optimisation metrics, plus handbook §10 extras."""
        soil = self.zone.soil
        theta = f["theta"]
        opened = f["decided_s"] > 0
        # README: hours above θ_FC count against the controller only within 24 h after it irrigated
        after_irrigation = opened.astype(float).rolling(24, min_periods=1).max() > 0
        above = theta > soil.theta_fc
        in_band = ((theta >= f["theta_refill"]) & ~above) | (above & ~after_irrigation)
        litres = f["litres"].sum()
        wasted = 0.0
        times = np.flatnonzero(opened.to_numpy())
        rain = f["rain_mm"].to_numpy()
        for t in times:   # handbook: irrigation followed within 24 h by at least its net depth of rain
            net_mm = f["decided_s"].iloc[t] / 3600.0 * self.zone.irrigation.flow_l_h \
                * self.zone.irrigation.application_efficiency / self.zone.area_m2
            if rain[t + 1:t + 25].sum() >= net_mm:
                wasted += f["decided_s"].iloc[t] / 3600.0 * self.zone.irrigation.flow_l_h
        return {
            "hours": int(len(f)),
            "time_in_band": float(in_band.mean()),
            "hours_below_floor": int((theta < soil.theta_wp + 0.02).sum()),
            "stress_hours": int((f["ks"] < 1).sum()),
            "water_l": float(litres),
            "water_l_m2": float(litres / self.zone.area_m2),
            "irrigations": int(opened.sum()),
            "wasted_before_rain_l": float(wasted),
            "drainage_mm": float(f["drainage"].sum()),
            "runoff_mm": float(f["runoff"].sum()),
            "irrigation_during_fault": int((opened & f["fault"]).sum()),
            "meets_success_metric": bool(in_band.mean() >= 0.95 and (theta < soil.theta_wp + 0.02).sum() == 0),
        }

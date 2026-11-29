"""
forecaster.py
Stand-in for the quantile regression forest until it is trained: a one-bucket
FAO-56 projection of root-zone θ from the current reading and forecasts as
issued, with the 10th percentile set below the median by a fixed offset per
horizon (the spread the bucket baseline shows on real data).

    forecaster = BucketForecaster(zone.soil, q10_offsets={6: -0.004, 24: -0.009, 48: -0.014})
    predictions = forecaster.predict(theta, kc, root_depth_m, fc_rain={6: ..., 24: ...}, fc_et0={...})

Written by Diego Revilla on 28-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

import math
from collections.abc import Mapping

from garden import Soil, ValidationError

from .controller import Quantiles

DEFAULT_Q10_OFFSETS: dict[int, float] = {6: -0.004, 24: -0.008, 48: -0.012}


class BucketForecaster:
    DEFAULT_DRAINAGE_TAU_H = 48.0       # as in training.WaterBalanceFeatures

    def __init__(self, soil: Soil, q10_offsets: Mapping[int, float] | None = None,
                 drainage_tau_h: float = DEFAULT_DRAINAGE_TAU_H):
        offsets = dict(DEFAULT_Q10_OFFSETS if q10_offsets is None else q10_offsets)

        # the 10th percentile can't sit above the median
        if any(off > 0 for off in offsets.values()):
            raise ValidationError("BucketForecaster", "10th-percentile offsets must be ≤ 0")

        if drainage_tau_h <= 0:
            raise ValidationError("BucketForecaster", "drainage time constant must be positive")

        self.soil, self.q10_offsets, self.drainage_tau_h = soil, offsets, drainage_tau_h

    def median(self, theta: float, kc: float, root_depth_m: float, rain_mm: float, et0_mm: float, horizon_h: int) -> float:
        """θ after `horizon_h` hours of forecast rain minus Kc·ET₀, draining above θ_FC."""
        projected = theta + (rain_mm - kc * et0_mm) / (1000.0 * root_depth_m)

        # water above field capacity drains away with time constant τ
        if projected > self.soil.theta_fc:
            projected = self.soil.theta_fc + (projected - self.soil.theta_fc) * math.exp(-horizon_h / self.drainage_tau_h)

        return max(projected, self.soil.theta_wp)

    def predict(self, theta: float, kc: float, root_depth_m: float,
                fc_rain: Mapping[int, float], fc_et0: Mapping[int, float]) -> dict[int, Quantiles]:
        """Quantiles per horizon; horizons whose forecast window is missing are left out."""
        out = {}

        # one prediction per horizon that has both forecast windows
        for h, offset in self.q10_offsets.items():
            rain, et0 = fc_rain.get(h), fc_et0.get(h)

            if rain is None or et0 is None or not (math.isfinite(rain) and math.isfinite(et0)):
                continue

            q50 = self.median(theta, kc, root_depth_m, rain, et0, h)
            out[h] = Quantiles(q10=q50 + offset, q50=q50)

        return out

"""
check_calibration.py
Compares, hour by hour, what the node sent (the manifest of `python -m gardening_node.synthetic`)
with what the server stored and with what the decision API used and decided.

Run by tools/calibration/run.sh, or on its own once the stack holds the messages:
    python tools/calibration/check_calibration.py tools/calibration/runs/<run>.json

Writes <run>.csv (one row per decision) and <run>.png (the chart) beside the manifest.

Written by Diego Revilla on 07-12-2026
Copyright University of Deusto
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

# The decision service's own request builder and store: the API is fed exactly as on the server
REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "decision"))

import psycopg  # noqa: E402

from decision.request import MAX_OPENINGS, MAX_READINGS, build_request, window  # noqa: E402
from decision.store import Store  # noqa: E402

META = json.loads((Path(__file__).parent / "metadata" / "calibration.json").read_text())


def parse_utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class Fields:
    """Reading fields of docs/contracts/readings.schema.json the check follows."""

    RAW = "soil_moisture_raw"
    SOIL_M3 = "soil_moisture"
    AIR_TEMP = "air_temp"
    HUMIDITY = "air_humidity"
    LIGHT = "light"
    STORED = (RAW, SOIL_M3, AIR_TEMP, HUMIDITY, LIGHT)
    STARTED = "irrigation_started"


@dataclass(frozen=True)
class Manifest:
    """What the node sent, and the soil settings it converted the raw counts with."""

    run_id: str
    device_id: str
    zone: str
    node: dict
    levels: list[dict]
    plan: str = "staircase"

    @classmethod
    def load(cls, path: Path) -> Manifest:
        doc = json.loads(path.read_text())

        return cls(doc["run_id"], doc["device_id"], doc["zone"], doc["node"], doc["levels"], doc.get("plan", "staircase"))

    @property
    def readings(self) -> list[dict]:
        return [r for level in self.levels for r in level["readings"]]

    @property
    def openings(self) -> list[dict]:
        """the irrigation_started events: one per command that opened the valve"""
        return [e for level in self.levels for e in level.get("events", []) if e["type"] == Fields.STARTED]

    @property
    def decisions(self) -> list[dict]:
        return [level for level in self.levels if level.get("decide", True)]

    @property
    def span(self) -> tuple[datetime, datetime]:
        stamps = [parse_utc(r["ts"]) for r in self.readings]

        return min(stamps), max(stamps)

    def node_theta(self, reading: dict) -> float | None:
        """θ as the node means it: the water it reports in the bed over the bed's soil volume"""

        # the node sends soil_moisture (m³ in the bed) since the soil conversion was added
        if reading.get(Fields.SOIL_M3) is not None:
            return reading[Fields.SOIL_M3] / self.node["soil_bed_volume_m3"]

        # an older node sends only the raw count: apply its two-point formula
        raw, dry, wet = reading[Fields.RAW], self.node["soil_raw_dry"], self.node["soil_raw_wet"]
        theta_dry, theta_wet = self.node.get("soil_theta_dry", 0.0), self.node.get("soil_theta_wet", 1.0)

        return None if raw is None else max(0.0, min(1.0, theta_dry + (raw - dry) * (theta_wet - theta_dry) / (wet - dry)))


@dataclass(frozen=True)
class Mismatch:
    ts: str
    field: str
    sent: object
    stored: object


class Transport:
    """Did every message reach the database with the values the node sent?"""

    def __init__(self, tolerance: float = META["value_tolerance"]) -> None:
        self.tolerance = tolerance

    def _same(self, sent, stored) -> bool:

        # a missing value must stay missing
        if sent is None or stored is None:
            return sent is None and stored is None

        return math.isclose(float(sent), float(stored), rel_tol=self.tolerance, abs_tol=self.tolerance)

    def compare(self, sent: list[dict], rows: list[dict]) -> tuple[list[str], list[Mismatch]]:
        """(ts of the readings that never arrived, field values that changed on the way)"""
        stored = {row["ts"]: row for row in rows}
        missing, changed = [], []

        # every sent reading, field by field
        for reading in sent:
            row = stored.get(parse_utc(reading["ts"]))

            if row is None:
                missing.append(reading["ts"])
                continue

            for name in Fields.STORED:
                if not self._same(reading.get(name), row.get(name)):
                    changed.append(Mismatch(reading["ts"], name, reading.get(name), row.get(name)))

        return missing, changed

    @staticmethod
    def missing_openings(sent: list[dict], rows: list[dict]) -> list[str]:
        """ts of the irrigation_started events the decision service cannot see as valve openings"""
        stored = {(row["started_at"], int(row["duration_s"])) for row in rows}

        return [e["ts"] for e in sent if (parse_utc(e["ts"]), e["duration_s"]) not in stored]


@dataclass
class LevelResult:
    """One decision: what the node meant, what the scenario scripted and what the API used and decided."""

    index: int
    decide_at: str
    raw: int | None
    node_theta: float | None
    air_temp: float | None
    phase: str = ""
    theta_true: float | None = None
    expect: list[str] = field(default_factory=list)
    ml_theta: float | None = None
    ml_air_temp: float | None = None
    probe_ok: bool | None = None
    rule: str | None = None
    irrigate: bool | None = None
    valve_s: int | None = None
    water_l: float | None = None
    theta_wp: float | None = None
    theta_refill: float | None = None
    theta_fc: float | None = None
    ignored: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def theta_error(self) -> float | None:
        return None if self.ml_theta is None or self.node_theta is None else self.ml_theta - self.node_theta

    @property
    def fidelity_error(self) -> float | None:
        """ML θ minus the θ the scenario scripted (staircase: none)"""
        return None if self.ml_theta is None or self.theta_true is None else self.ml_theta - self.theta_true


class DecisionProbe:
    """Asks the decision API at each decide_at, fed from the database as on the server."""

    def __init__(self, store: Store, api_url: str = META["api_url"]) -> None:
        self.store = store
        self.url = api_url + META["decisions_route"]

    def _post(self, body: dict) -> dict:
        request = urllib.request.Request(self.url, data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json"})

        with urllib.request.urlopen(request, timeout=META["api_timeout_s"]) as response:
            return json.loads(response.read())

    def probe(self, manifest: Manifest, level: dict) -> LevelResult:
        last = level["readings"][-1]
        result = LevelResult(level["index"], level["decide_at"], last[Fields.RAW], manifest.node_theta(last),
                             last.get(Fields.AIR_TEMP), level.get("phase", ""), level.get("theta"), level.get("expect", []))
        decide_at = parse_utc(level["decide_at"])
        since, until = window(decide_at)

        # the request the decision service would build at decide_at
        rows = self.store.readings(manifest.device_id, manifest.zone, since, until, MAX_READINGS)
        openings = self.store.openings(manifest.zone, since, until, MAX_OPENINGS)
        body = build_request(manifest.zone, manifest.device_id, decide_at, rows, openings)

        # ask the API; a problem answer is part of the result
        try:
            answer = self._post(body)
        except urllib.error.HTTPError as exc:
            result.error = f"HTTP {exc.code}: {exc.read().decode(errors='replace')[:200]}"
            return result

        d = answer["diagnostics"]
        result.ml_theta, result.ml_air_temp, result.probe_ok = d["theta_rz"], d["air_temp_c"], d["probe_ok"]
        result.theta_wp, result.theta_refill, result.theta_fc = d["theta_wp"], d["theta_refill"], d["theta_fc"]
        result.rule, result.irrigate = answer["rule"], answer["irrigate"]
        result.valve_s, result.water_l = answer["valve_s"], answer["water_l"]
        result.ignored = answer["model"]["ignored_inputs"]
        result.warnings = [w["code"] for w in answer["warnings"]]

        return result


@dataclass(frozen=True)
class Fit:
    """ml_theta ≈ gain · node_theta + offset over the levels where both exist."""

    gain: float
    offset: float
    max_abs_error: float
    points: int


class Agreement:
    """Do the node's θ and the ML's θ agree in magnitude and value?"""

    FLAT = 1e-12  # variance of node values below this is rounding noise: the node values are constant

    def __init__(self, tolerances: dict = META["agreement"]) -> None:
        self.tolerances = tolerances

    def fit(self, node: list[float | None], ml: list[float | None]) -> Fit | None:
        """the least-squares line of ml on node, or None with fewer than 2 usable levels"""
        pairs = [(x, y) for x, y in zip(node, ml) if x is not None and y is not None]

        # a line needs two points with different node values
        if len(pairs) < 2:
            return None

        mean_x = sum(x for x, _ in pairs) / len(pairs)
        mean_y = sum(y for _, y in pairs) / len(pairs)
        var_x = sum((x - mean_x) ** 2 for x, _ in pairs)

        if var_x < self.FLAT:
            return None

        # ordinary least squares, closed form (no numpy in the CI environment of this tool)
        gain = sum((x - mean_x) * (y - mean_y) for x, y in pairs) / var_x
        offset = mean_y - gain * mean_x

        # the direct disagreement, not the residual: a pure scale error fits a line perfectly
        max_abs_error = max(abs(y - x) for x, y in pairs)

        return Fit(gain, offset, max_abs_error, len(pairs))

    def calibrated(self, fit: Fit) -> bool:
        """gain ≈ 1, offset ≈ 0 and no level further apart than the tolerance"""
        t = self.tolerances

        return (abs(fit.gain - 1.0) <= t["max_gain_error"] and abs(fit.offset) <= t["max_offset"]
                and fit.max_abs_error <= t["max_abs_error"])


@dataclass(frozen=True)
class PhaseVerdict:
    """The rules the API chose during one scenario phase, against the ones the phase should provoke."""

    phase: str
    hours: int
    rules: Counter
    expect: tuple

    @property
    def ok(self) -> bool:
        return not self.expect or any(rule in self.rules for rule in self.expect)

    @classmethod
    def per_phase(cls, results: list[LevelResult]) -> list[PhaseVerdict]:
        """one verdict per phase, in scenario order"""
        phases: dict[str, list[LevelResult]] = {}

        for r in results:
            phases.setdefault(r.phase, []).append(r)

        return [cls(name, len(rs), Counter(r.rule or "error" for r in rs), tuple(rs[0].expect)) for name, rs in phases.items()]


class Report:
    """The verdict, printed for people."""

    @staticmethod
    def _num(value, digits: int = 3) -> str:
        return "—" if value is None else f"{value:.{digits}f}"

    def transport(self, sent: int, missing: list[str], changed: list[Mismatch], openings: int, lost: list[str]) -> bool:
        print(f"\n== Transport (node → MQTT → rule → SQS → ingest → PostgreSQL): {sent} readings, {openings} openings")

        # what was lost or altered on the way
        if missing:
            print(f"  FAIL {len(missing)} readings never stored, first {missing[0]} (look at the DLQ / ingest logs)")
        for m in changed[:10]:
            print(f"  FAIL {m.ts} {m.field}: sent {m.sent!r}, stored {m.stored!r}")
        if lost:
            print(f"  FAIL {len(lost)} valve openings not visible to the decision service, first {lost[0]}")
        if not (missing or changed or lost):
            print("  OK   every reading and valve opening stored with the values sent")

        return not (missing or changed or lost)

    def levels(self, results: list[LevelResult]) -> bool:
        print(f"\n== Node → decision API, {len(results)} decisions (θ in m³/m³)")
        print(f"  {'hour':>4} {'phase':<17} {'raw':>5} {'node θ':>7} {'script':>7} {'ML θ':>6} {'air':>6} "
              f"{'ML air':>6}  {'rule':<19} {'water':>6}  notes")
        air_ok = True

        # one line per decision; air temperature must come through unchanged
        for r in results:
            same_air = r.error is None and r.air_temp is not None and r.ml_air_temp is not None \
                and math.isclose(r.air_temp, r.ml_air_temp, abs_tol=META["value_tolerance"])
            air_ok &= same_air or (r.error is None and r.air_temp is None and r.ml_air_temp is None)
            notes = r.error or ", ".join(([] if r.probe_ok else ["probe flagged"]) +
                                         [w for w in r.warnings if w not in META["quiet_warnings"]])
            print(f"  {r.index:>4} {r.phase[:17]:<17} {r.raw if r.raw is not None else '—':>5} {self._num(r.node_theta):>7} "
                  f"{self._num(r.theta_true):>7} {self._num(r.ml_theta):>6} {self._num(r.air_temp, 1):>6} "
                  f"{self._num(r.ml_air_temp, 1):>6}  {(r.rule or '—'):<19} {self._num(r.water_l, 1):>6}  {notes}")

        print(f"  {'OK  ' if air_ok else 'FAIL'} air_temp reaches the model unchanged")

        # fields the model accepts but does not use cannot be checked against it
        ignored = sorted({name for r in results for name in r.ignored})
        if ignored:
            print(f"  NOTE the model ignores {', '.join(ignored)}: only checked up to the database")

        return air_ok

    def fidelity(self, results: list[LevelResult]) -> bool | None:
        """ML θ against the scripted θ: the reading path and the ML's own calibration, end to end"""
        errors = [abs(r.fidelity_error) for r in results if r.fidelity_error is not None]

        if not errors:
            return None

        ok = max(errors) <= META["fidelity_tolerance"]
        print(f"\n== ML θ against the scripted θ ({len(errors)} hours)")
        print(f"  {'OK  ' if ok else 'FAIL'} largest gap {max(errors):.4f} m³/m³ (tolerance {META['fidelity_tolerance']}: "
              "one ADC count of noise)")

        return ok

    def phases(self, verdicts: list[PhaseVerdict]) -> bool | None:
        if not verdicts or not any(v.expect for v in verdicts):
            return None

        print("\n== Scenario: the rule of each phase")

        for v in verdicts:
            seen = ", ".join(f"{rule} ×{n}" for rule, n in v.rules.most_common())
            print(f"  {'OK  ' if v.ok else 'FAIL'} {v.phase:<17} {v.hours:>2} h  expected {' / '.join(v.expect)}; got {seen}")

        return all(v.ok for v in verdicts)

    def agreement(self, fit: Fit | None, calibrated: bool | None) -> None:
        print("\n== Soil moisture agreement (ML θ against node θ)")

        if fit is None:
            print("  PENDING fewer than 2 levels with both θ: no line to fit")
            return

        print(f"  ML θ ≈ {fit.gain:.3f} · node θ {fit.offset:+.3f} over {fit.points} levels; "
              f"largest gap {fit.max_abs_error:.3f} m³/m³")
        print(f"  {'OK   calibrated' if calibrated else 'FAIL not calibrated'}")


class Chart:
    """The run as a figure: soil moisture, air temperature, the rule chosen and the water, per hour."""

    # Reference categorical slots (dataviz palette, light): identity of each series, in fixed order
    ML, NODE, SCRIPT = "#257de0", "#f47230", "#00b894"
    INK, MUTED, GRID, SURFACE = "#191919", "#666666", "#e6e6e6", "#ffffff"
    RULES = ("frost guard", "sensor fault", "blind dose", "recently irrigated", "emergency", "at field capacity",
             "rain expected", "refill", "no need")

    def __init__(self, manifest: Manifest, results: list[LevelResult]) -> None:
        self.manifest, self.results = manifest, results

    def _axes_style(self, ax, ylabel: str) -> None:
        ax.set_ylabel(ylabel, color=self.MUTED, fontsize=9)
        ax.grid(axis="y", color=self.GRID, linewidth=0.8)
        ax.set_axisbelow(True)
        ax.tick_params(colors=self.MUTED, labelsize=8, length=0)
        for side in ("top", "right", "left"):
            ax.spines[side].set_visible(False)
        ax.spines["bottom"].set_color(self.GRID)

    def _phases(self, axes, times) -> None:
        """a light band on every other phase, each named above the top panel"""
        start, ordinal = 0, 0

        for k in range(1, len(self.results) + 1):

            # extend the run while the phase continues
            if k < len(self.results) and self.results[k].phase == self.results[start].phase:
                continue

            left, right = times[start] - timedelta(minutes=30), times[k - 1] + timedelta(minutes=30)
            if ordinal % 2 == 0:
                for ax in axes:
                    ax.axvspan(left, right, color="#f4f4f4", zorder=0, linewidth=0)
            if self.results[start].phase:
                # two rows, so the names of short neighbouring phases do not collide
                axes[0].text(left + (right - left) / 2, 1.02 + 0.06 * (ordinal % 2), self.results[start].phase,
                             ha="center", va="bottom",
                             transform=axes[0].get_xaxis_transform(), fontsize=8, color=self.MUTED)
            start, ordinal = k, ordinal + 1

    def save(self, path: Path) -> None:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.dates as mdates
        import matplotlib.pyplot as plt

        rs = self.results
        times = [parse_utc(r.decide_at) for r in rs]
        fig, axes = plt.subplots(4, 1, figsize=(15, 11), sharex=True, gridspec_kw={"height_ratios": [3, 1.6, 2, 1.4]})
        fig.patch.set_facecolor(self.SURFACE)
        theta_ax, air_ax, rule_ax, water_ax = axes
        self._phases(axes, times)
        first = next((r for r in rs if r.theta_fc is not None), None)

        # 1. soil moisture: scripted truth, what the ML used, what the node meant
        if first is not None:
            for value, label in ((first.theta_fc, "θ_FC"), (first.theta_refill, "θ_refill"),
                                 (first.theta_wp + 0.04, "emergency"), (first.theta_wp, "θ_WP")):
                theta_ax.axhline(value, color=self.MUTED, linewidth=0.8, linestyle=(0, (4, 3)), zorder=1)
                theta_ax.text(1.005, value, label, transform=theta_ax.get_yaxis_transform(), fontsize=8,
                              color=self.MUTED, va="center", clip_on=False)
        series = [("scripted θ", [r.theta_true for r in rs], self.SCRIPT, "-"),
                  ("ML θ (diagnostics.theta_rz)", [r.ml_theta for r in rs], self.ML, "-"),
                  ("node θ (soil_moisture / bed volume)", [r.node_theta for r in rs], self.NODE, "-")]
        for label, values, color, style in series:
            if any(v is not None for v in values):
                theta_ax.plot(times, [math.nan if v is None else v for v in values], color=color, linewidth=2,
                              linestyle=style, label=label, zorder=3, marker="o" if label.startswith("ML") else None,
                              markersize=3)
        theta_ax.legend(loc="upper right", fontsize=8, frameon=False, ncol=3)
        self._axes_style(theta_ax, "soil moisture θ (m³/m³)")

        # 2. air temperature: sent by the node, used by the ML (frost guard)
        air_ax.axhline(2.0, color=self.MUTED, linewidth=0.8, linestyle=(0, (4, 3)))
        air_ax.text(1.005, 2.0, "frost guard", transform=air_ax.get_yaxis_transform(), fontsize=8, color=self.MUTED,
                    va="center", clip_on=False)
        air_ax.plot(times, [math.nan if r.air_temp is None else r.air_temp for r in rs], color=self.NODE, linewidth=2,
                    label="air_temp sent")
        air_ax.plot(times, [math.nan if r.ml_air_temp is None else r.ml_air_temp for r in rs], color=self.ML,
                    linewidth=0, marker="o", markersize=3, label="air_temp_c the ML used")
        air_ax.legend(loc="upper right", fontsize=8, frameon=False, ncol=2)
        self._axes_style(air_ax, "air (°C)")

        # 3. the rule of the behavior tree, filled when it irrigates
        rows = {rule: k for k, rule in enumerate(reversed(self.RULES))}
        for r, t in zip(rs, times):
            if r.rule in rows:
                rule_ax.scatter(t, rows[r.rule], s=34, zorder=3, color=self.ML if r.irrigate else self.SURFACE,
                                edgecolors=self.ML, linewidths=1.5)
        rule_ax.set_yticks(list(rows.values()), list(rows.keys()))
        rule_ax.set_ylim(-0.7, len(rows) - 0.3)
        self._axes_style(rule_ax, "rule (● irrigate, ○ hold)")

        # 4. water: the ML's dose per decision, and the openings the scenario scripted
        water_ax.bar(times, [r.water_l or 0 for r in rs], width=timedelta(minutes=40), color=self.ML,
                     label="water_l decided by the ML", zorder=3)
        opened = [parse_utc(e["ts"]) for e in self.manifest.openings if parse_utc(e["ts"]) >= times[0] - timedelta(hours=1)]
        if opened:
            water_ax.scatter(opened, [0] * len(opened), marker="^", s=70, color=self.SCRIPT, zorder=4,
                             label="valve opened (scripted)", clip_on=False)
        water_ax.legend(loc="upper left", fontsize=8, frameon=False, ncol=2)
        self._axes_style(water_ax, "water (L)")
        water_ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b\n%H:%M"))

        m = self.manifest
        fig.suptitle(f"Calibration check · {m.plan} · {m.device_id} in {m.zone} · run {m.run_id[:8]}",
                     x=0.01, ha="left", fontsize=12, color=self.INK)
        fig.text(0.01, 0.955, "Synthetic data sent by the node (gardening_node.synthetic), stored by the local server "
                 "stack and decided by the decision API. Times are each decision's decide_at (UTC).",
                 fontsize=8, color=self.MUTED)
        fig.tight_layout(rect=(0, 0, 0.95, 0.94))
        fig.savefig(path, dpi=130, facecolor=self.SURFACE)
        plt.close(fig)


class CalibrationCheck:
    """The whole check over one manifest."""

    def __init__(self, manifest: Manifest, database_url: str = META["database_url"]) -> None:
        self.manifest = manifest
        self.store = Store(lambda: psycopg.connect(database_url, autocommit=True, connect_timeout=5))
        self.report = Report()

    def stored(self) -> tuple[list[dict], list[dict]]:
        """the stored readings of the run, and the valve openings around it"""
        first, last = self.manifest.span
        readings = self.store.readings(self.manifest.device_id, self.manifest.zone, first, last, 100000)
        openings = self.store.openings(self.manifest.zone, first - timedelta(hours=1), last, 100000)

        return readings, openings

    def wait_for_ingest(self) -> tuple[list[dict], list[dict]]:
        """the stored rows once every sent message is in, or whatever arrived before the timeout"""
        expected = {parse_utc(r["ts"]) for r in self.manifest.readings}
        opened = len(self.manifest.openings)
        deadline = time.monotonic() + META["ingest_timeout_s"]

        # poll: ingest long-polls SQS, so the last messages may take a few seconds
        while True:
            readings, openings = self.stored()

            if (expected <= {row["ts"] for row in readings} and len(openings) >= opened) or time.monotonic() > deadline:
                return readings, openings

            time.sleep(META["poll_interval_s"])

    def outputs(self, results: list[LevelResult], path: Path) -> None:
        """one CSV row per decision, and the chart"""
        with path.with_suffix(".csv").open("w", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(asdict(results[0]).keys()))
            writer.writeheader()
            writer.writerows(asdict(r) for r in results)

        Chart(self.manifest, results).save(path.with_suffix(".png"))
        print(f"\nchart {path.with_suffix('.png')}\ntable {path.with_suffix('.csv')}")

    def run(self, path: Path | None = None) -> int:
        m = self.manifest
        print(f"run {m.run_id}: {m.plan}, {m.device_id} in {m.zone}, {len(m.levels)} h, {len(m.decisions)} decisions; "
              f"node soil settings {m.node}")

        # transport first: a lost message would explain any later difference
        readings, openings = self.wait_for_ingest()
        missing, changed = Transport().compare(m.readings, readings)
        lost = Transport.missing_openings(m.openings, openings)
        transport_ok = self.report.transport(len(m.readings), missing, changed, len(m.openings), lost)

        # then what the model made of every decision hour
        probe = DecisionProbe(self.store)
        results = [probe.probe(m, level) for level in m.decisions]
        air_ok = self.report.levels(results)
        fidelity_ok = self.report.fidelity(results)
        phases_ok = self.report.phases(PhaseVerdict.per_phase(results))

        agreement = Agreement()
        fit = agreement.fit([r.node_theta for r in results], [r.ml_theta for r in results])
        calibrated = None if fit is None else agreement.calibrated(fit)
        self.report.agreement(fit, calibrated)

        if path is not None:
            self.outputs(results, path)

        verdicts = (transport_ok, air_ok, fidelity_ok, phases_ok, calibrated)
        return 0 if all(v is not False for v in verdicts) else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[1])
    parser.add_argument("manifest", type=Path, help="manifest written by gardening_node.synthetic")
    parser.add_argument("--database-url", default=META["database_url"])
    args = parser.parse_args(argv)

    return CalibrationCheck(Manifest.load(args.manifest), args.database_url).run(args.manifest)


if __name__ == "__main__":
    sys.exit(main())

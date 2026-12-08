# Decision model

How the system decides **whether** to water a bed, **how much**, and **when** to open the valve. The
model lives in [`ML/src/control/`](https://github.com/asieramigorena/smart-gardening/tree/main/ML/src/control)
and is served by the decision API
([`ML/src/service/`](https://github.com/asieramigorena/smart-gardening/blob/main/ML/src/service/README.md)).
The design notes (success metric, inputs, dose formula) are in
[`ML/docs/README.md`](https://github.com/asieramigorena/smart-gardening/blob/main/ML/docs/README.md).

## The goal

From [`ML/docs/README.md`](https://github.com/asieramigorena/smart-gardening/blob/main/ML/docs/README.md):

- Keep root-zone moisture θ between θ_refill and field capacity θ_FC for at least 95 % of hours,
  and **never** below the wilting point θ_WP + 0.02.
- Use as little water as possible, always measured against a **baseline threshold controller**
  (water when θ < θ_refill).

θ is the volumetric water content (m³ of water per m³ of soil). θ_WP, θ_FC and θ_sat come from the
bed's soil (`garden.toml`, built-in textures such as `loam`); θ_refill sits between θ_WP and θ_FC.

## Inputs

| Input | From | Used for |
|---|---|---|
| Soil probe raw counts, last 72 h | The node's readings | θ now and its history (after calibration with `devices.toml`) |
| Air temperature, last 3 h | DHT11 | Frost guard |
| Valve openings, last 72 h | `irrigation_events` | Do not water twice; water balance |
| Zone: location, soil, crop and sowing date, area, valve flow | `garden.toml` | Thresholds, crop water use, litres → seconds |
| Rain, rain probability, ET₀: past 3 days and next 3 days | Open-Meteo, cached 1 h per location | Forecast of θ, rain skips |

Light, air humidity and the node's own `soil_moisture` (m³) are accepted but not used by this model
version; the response lists them in `model.ignored_inputs`.

## Steps

```mermaid
flowchart TD
    A["Validate request<br/>(JSON Schema + 72 h rules)"] --> B["Look up zone (garden.toml)<br/>and probe calibration (devices.toml)"]
    B --> C["Raw counts → θ, resample hourly,<br/>quality checks: missing, stuck, out of range, jumps"]
    C --> D["Weather from Open-Meteo (or cache)"]
    D --> E["Forecast θ at 6, 24, 48 h<br/>(FAO-56 bucket forecaster)"]
    E --> F["Behavior tree"]
    F --> G["Dose → valve seconds →<br/>openings of ≤ 900 s with soak pauses"]
    G --> H["Validate response, answer"]
```

## The forecaster

[`forecaster.py`](https://github.com/asieramigorena/smart-gardening/blob/main/ML/src/control/forecaster.py)
(`BucketForecaster`) projects θ 6, 24 and 48 h ahead with a one-bucket FAO-56 water balance: θ plus
forecast rain minus crop evapotranspiration (Kc · ET₀) over the root depth, draining above field
capacity. It returns a median and a 10th percentile (the median minus a fixed spread per horizon),
assuming no irrigation. Forecasts are used **as issued** at decision time, never values observed
later.

It is the production **stand-in for a quantile regression forest**. The forest and the baselines
were developed on research data (the USCRN station near Darrington, WA, an unirrigated grassland,
plus Open-Meteo forecasts as issued) in
[`ML/notebooks/`](https://github.com/asieramigorena/smart-gardening/tree/main/ML/notebooks); the
API reports which one it used in `model.forecaster` (`bucket` in the deployed version
`decision-1.0.0+bucket`).

## The behavior tree

[`controller.py`](https://github.com/asieramigorena/smart-gardening/blob/main/ML/src/control/controller.py)
builds a behavior tree with the small engine in
[`tree.py`](https://github.com/asieramigorena/smart-gardening/blob/main/ML/src/control/tree.py). The
tree tries the rules in this order and the first one that applies decides:

| # | Rule | Waters? | When |
|---|---|---|---|
| 1 | `frost guard` | no | The newest air temperature of the last 3 h is ≤ 2 °C (DHT11 accuracy is ±2 °C), so water does not freeze on plants or in the lines |
| 2 | `sensor fault` | no | No good probe reading in the last 2 h (missing, stuck or out of range) |
| 3 | `blind dose` | yes | The probe has been down for over 48 h and the water balance says the bed is dry: a conservative dose (refill fraction 0.5 instead of 0.8) |
| 4 | `recently irrigated` | no | The valve opened less than 6 h ago: let the water spread before judging the probe again |
| 5 | `emergency` | yes | θ ≤ θ_WP + 0.04: refill to field capacity now, rain or not |
| 6 | `at field capacity` | no | θ is at or above θ_FC |
| 7 | `rain expected` | no | The bed will need water within 24 h, but forecast rain covers at least 80 % of the dose |
| 8 | `refill` | yes | θ is forecast to drop below θ_refill within 24 h and rain does not cover the dose: refill 80 % of the deficit |
| 9 | `no need` | no | θ stays above θ_refill for the next 24 h |

Every tick records the path through the tree, so each decision can be explained afterwards: the
API returns it in `diagnostics`, and `rule` and `reason` (one sentence for people) are stored in
`decisions.reason` as `"<rule>: <reason>"` and shown in Grafana. Rain skips always contain the word
"rain", which the Grafana water-savings panel counts.

The settings (refill fraction 0.8, look-ahead 24 h, minimum interval 6 h, soak 45 min, cap of 4 h
of valve time per decision, frost threshold 2 °C, and others) are in `ControllerSettings`.

## From a dose to valve openings

The dose in mm becomes valve seconds with the bed area, the valve flow and the irrigation method's
application efficiency:

```
t = λ · 1000 · (θ_FC − θ) · Z_r · A / (E_a · Q)        hours (× 3600 for seconds)
```

(λ refill fraction, Z_r root depth, A bed area, E_a application efficiency, Q flow in L/h.)

That time is then cut into **openings of at most 900 s (15 minutes)**, the limit of one MQTT
command (`commands.schema.json`; the controller reads the limit from the schema). When the
emitters deliver water faster than the soil's intake rate, groups of openings are separated by a
**45-minute soak pause** ("cycle and soak"), so the water soaks in instead of running off. The
response's `schedule` lists the openings; the decision service sends each one as a command and waits
for its `irrigation_finished` before sending the next.

## Safety rules

- **When in doubt, do not water.** Any API error, invalid request or contract breach means no
  irrigation that hour; a missed hour costs nothing, a wrong dose can flood the bed.
- A faulty probe is a decision (`sensor fault`, hold), not an error.
- No forecast is not an error either: the model decides on the current reading alone, like a
  threshold controller, and warns `forecast_unavailable`.
- One decision is capped at 4 h of valve time (`max_valve_s`), against a runaway dose.
- The response is validated against its schema before it is sent; a breach returns 500 rather than
  a malformed decision.

## Testing the model

- Unit tests: `ML/tests/test_control.py` (tree, controller, forecaster) and `test_service.py` (API,
  with a fake weather source). CI runs them in the `Python / ml` job.
- The calibration check plays a 120 h scenario (moist, drying, dry, watered, hot day, frost night,
  probe fault) through the real server stack and checks that each phase gets the expected rule; see
  [Tooling and CI](Tooling-and-CI#calibration-check).
- The ML dashboard's Controller tab runs the tree for any bed and hour with what-ifs; see
  [Dashboards](Dashboards#ml-dashboard).

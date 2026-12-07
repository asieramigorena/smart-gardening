# Calibration check: node → server → ML

Do the values the node sends reach the decision API with the same magnitude and meaning? The node
publishes a staircase of **known** values, the server's reading path stores them, and the decision
API is asked about each step. The checker then compares, level by level, what the node meant
with what the model used.

```sh
./dev.sh setup                                                  # once: .venv
tools/calibration/run.sh <user>@<node-host>                     # the scenario; asks the SSH password once
tools/calibration/run.sh <user>@<node-host> --plan staircase    # the raw-count sweep
tools/calibration/run.sh <user>@<node-host> --keep              # leave the stack up afterwards
tools/calibration/run.sh <user>@<node-host> --reuse --device pi-02 --zone bed-2   # as another node, on the running stack
ML_SITE_CONFIG=<folder> tools/calibration/run.sh <user>@<node-host>            # the API on another garden.toml/devices.toml
```

The decision API reads `garden.toml` and `devices.toml` from a mounted folder (`ML/config` by
default), as on the server. Edits to them are picked up while the stack runs: add a zone, soil or
device and send with `--reuse`, without rebuilding anything. A device sent with `--device` must
also exist in the database (`DB/migrations`).

Each run leaves in `runs/` (git-ignored) the manifest (`<run>.json`, everything the node sent),
one row per decision (`<run>.csv`) and the chart (`<run>.png`): soil moisture (scripted, ML,
node), air temperature (sent, used), the rule of every decision and the water it asked for.

## What runs where

```
node (Pi)                                     laptop (Docker, stack/docker-compose.yml)
gardening_node.synthetic ── ssh -R 11883 ──▶ mosquitto ─▶ iot-rule ─▶ elasticmq ─▶ ingest ─▶ postgres
  same build_reading/encode                  (IoT Core)  (topic rule) (SQS)      unchanged   migrations
  as the service                                                                             │
                                          check_calibration.py ── decision/request.py ◀──────┘
                                                    └──────── POST /v1/decisions ─▶ decision-api (unchanged ML image)
```

- **The node** runs this checkout's `node/src` from `~/smart-gardening-calibration`, with the
  service's virtualenv. The running service, its clone and its configuration are not touched.
  It takes the soil settings (`SOIL_RAW_DRY`, `SOIL_RAW_WET`, bed size) from its `node.env`, so the
  check tests the node's real conversion.
- **The stand-ins** behave like the AWS parts: `stack/iot_rule/iot_rule.py` adds `device_id`,
  `kind` and `received_at` as the topic rule in `infra/main/iot.tf` does, and ElasticMQ plays SQS,
  so `ingest` runs unchanged.
- **The decision service is not started.** It publishes commands to AWS IoT and decides "now".
  Instead, the checker uses its request builder (`decision/decision/request.py`) and its store
  queries over the stored readings, so the API gets exactly what the server would send at each
  level's `decide_at`.
- The broker listens on the laptop's loopback only. The node reaches it through the SSH tunnel,
  so nothing is open on the network. The synthetic readings are backdated, so they must never go
  to IoT Core: `synthetic.py` only speaks plain MQTT, which IoT Core refuses.

## The scenario (default)

120 hours, readings every 15 minutes, written in θ and encoded to raw counts with the ML's own
calibration of the device (`devices.toml`, passed by `run.sh`). The first 48 h are
history; the API is asked at every hour of the last 72 h, so each request has a full window and
the live forecast covers it. The series ends at the **laptop's** clock, so a wrong node clock
cannot push it out of the forecast. Valve openings are sent as `irrigation_started` /
`irrigation_finished` events, as the valve reports them.

| Phase | Hours | What happens | Rule it should provoke |
|---|---|---|---|
| moist | 8 | θ 0.268 → 0.252 after a watering in the history | at field capacity |
| drying | 12 | θ 0.250 → 0.215 | no need / refill / rain expected |
| dry | 8 | θ 0.212 → 0.185 | refill / rain expected |
| watered | 6 | valve opens 2 × 900 s, θ back to 0.248 | recently irrigated |
| hot day | 14 | 32–38 °C, θ dries fast to 0.150 | emergency (θ ≤ θ_WP + 0.04) |
| frost night | 10 | −2.5–0.5 °C, θ still low | frost guard (it wins over the emergency) |
| probe fault | 6 | `soil_moisture_raw` null | sensor fault (after the 2 h the last reading stays fresh) |
| probe back, dry | 1 | θ 0.138 | emergency |
| watered again | 7 | valve opens, θ 0.250 | recently irrigated |

The phases live in `SCENARIO` in `node/src/gardening_node/synthetic.py`; the checker passes a
phase when at least one of its hours got one of the expected rules. Rules not covered: `blind
dose` (needs a 48 h outage) and `rain expected` (depends on the live forecast, which cannot be
scripted).

## The staircase

`--levels` hours (24 by default) ending at the last full hour of the node's clock. Each level
holds four readings in one hour, and the API is asked 5 minutes before the hour ends, so the
level is the model's newest hour:

| Field | Sweep | Reaches the model? |
|---|---|---|
| `soil_moisture_raw` | 4095 → 0 (the soil dries; rising θ without water is flagged as a faulty probe) | yes, as θ through `devices.toml` |
| `air_temp` | −5 → 35 °C | yes, unchanged (frost guard) |
| `air_humidity` | 20 → 90 % | stored, ignored by the model |
| `light` | 0 → 100 % | stored, ignored by the model |
| `soil_moisture` (m³ in the bed) | from the raw count, by the node | stored, ignored by the model |

## Reading the report

1. **Transport**: every reading stored with the values sent (lost → look at the DLQ and the
   `ingest` logs).
2. **Per decision**: `node θ` is what the node means (`soil_moisture` / bed volume), `ML θ` is
   `diagnostics.theta_rz`. Notes list the API's warnings and `probe flagged` when the model
   distrusted the level.
3. **ML θ against the scripted θ** (scenario): the reading path plus the ML's own calibration,
   end to end; at most one ADC count of noise apart.
4. **Rule of each phase** (scenario): see the table above.
5. **Agreement**: the line `ML θ ≈ gain · node θ + offset` and the largest gap. It counts as
   calibrated when gain ≈ 1, offset ≈ 0 and no level is further apart than the tolerances in
   `metadata/calibration.json`.

`run.sh` also compares the node's clock with the laptop's. The node stamps its readings with its
own clock, and the decision service only reads the last 72 h, so a node more than 3 days behind
is invisible to the model.

Exit code 0 when every check passes (the agreement once it is implemented).
Manifests are kept in `runs/` (git-ignored); rerun the checker on one with
`.venv/bin/python tools/calibration/check_calibration.py tools/calibration/runs/<file>.json` while
the stack is up (`--keep`).

## Tests

`python -m unittest discover -s tools/calibration` (no stack needed; CI runs it in the ingest job).
The node side is tested in `node/tests/test_synthetic.py`.

# Message contract

This folder is the **source of truth** for the MQTT messages exchanged between the devices
(Raspberry Pi), AWS IoT Core and the server, and for the HTTP API of the decision model. If the code and this contract disagree, the code is
wrong. Any change here needs the agreement of everyone who produces or consumes the message.

| File | What it is |
|---|---|
| `readings.schema.json` | Sensor readings, device → cloud |
| `commands.schema.json` | Irrigation commands, cloud → device |
| `events.schema.json` | What happened to a command, device → cloud |
| `decision_request.schema.json` | Body of `POST /v1/decisions`: a node's recent readings → decision API |
| `decision_response.schema.json` | The decision: irrigate or hold, and the valve schedule |
| `decision_api.openapi.yaml` | OpenAPI 3.1 description of the decision API (endpoints, statuses, examples); references the two schemas above |
| `examples/valid/`, `examples/invalid/` | Example payloads; the name prefix selects the schema |
| `test_contracts.py` | Checks the schemas and that every example passes or fails as expected |

The schemas use JSON Schema draft 2020-12.

## Topics

| Topic | Direction | Publisher | Subscriber | Schema |
|---|---|---|---|---|
| `smart-gardening/{device_id}/readings` | device → cloud | Pi | IoT rule → SQS → ingestion | `readings` |
| `smart-gardening/{device_id}/commands` | cloud → device | decision service | Pi | `commands` |
| `smart-gardening/{device_id}/events` | device → cloud | Pi | IoT rule → SQS → ingestion | `events` |
| `smart-gardening/{device_id}/metrics` | device → cloud | Pi | IoT rule → SQS → ingestion | `metrics` |

- `{device_id}` is the IoT thing name of the device (e.g. `pi-01`), which is also its MQTT
  client ID. The IoT policy only lets a device use its own topics.
- All messages are published and subscribed with **QoS 1** (at least once). Consumers must
  therefore tolerate duplicates: readings are deduplicated by `(device_id, ts)`, commands and
  events by `command_id`.
- Payloads are UTF-8 JSON objects.

## Common fields

- `schema_version`: integer, currently `1`. Bumped on any breaking change (removing or renaming a
  field, changing a type or a range). Unknown fields are rejected (`additionalProperties: false`),
  so adding a field also means updating the schema first.
- Timestamps (`ts`, `issued_at`, `expires_at`): ISO 8601 / RFC 3339 **in UTC with a trailing `Z`**,
  optionally with up to 6 fractional digits: `2026-11-19T10:15:00Z`, `2026-11-19T10:15:00.250Z`.
  Offsets such as `+01:00` are rejected. Devices must keep their clock in sync (NTP).
- `zone`: lowercase key of the irrigation zone (`^[a-z0-9][a-z0-9_-]{0,31}$`). Each zone has one valve.
- `device_id`: `^[A-Za-z0-9_-]{1,64}$`.

## readings

Sent periodically by each device.

| Field | Type | Required | Notes |
|---|---|---|---|
| `schema_version` | `1` | yes | |
| `device_id` | string | yes | The topic wins if they differ (see rules) |
| `zone` | string | yes | |
| `ts` | UTC timestamp | yes | When the reading was taken |
| `soil_moisture_raw` | integer 0-4095 or `null` | yes (key) | Raw 12-bit ADC value, uncalibrated |
| `soil_moisture` | number ≥ 0 or `null` | no | m³ of water in the whole bed — the node always sends it; with the default values it is a placeholder until `SOIL_RAW_DRY`/`SOIL_RAW_WET` and the bed size are configured (see [Soil moisture in m3](../../node/README.md#soil-moisture-in-m3)) |
| `air_temp` | number -40-80 or `null` | no | °C |
| `air_humidity` | number 0-100 or `null` | no | % relative humidity |
| `light` | number 0-100 or `null` | no | % of the sensor range |

A sensor that fails to read is sent as `null`, never as a made-up value such as `0` or `-1`.
`soil_moisture_raw` is the one key that must always be present (as `null` if it fails).

```json
{
  "schema_version": 1,
  "device_id": "pi-01",
  "zone": "bed-1",
  "ts": "2026-11-19T10:15:00Z",
  "soil_moisture_raw": 2310,
  "soil_moisture": 0.166,
  "air_temp": 14.2,
  "air_humidity": 63.0,
  "light": 72
}
```

## commands

Sent by the decision service to start irrigating one zone.

| Field | Type | Required | Notes |
|---|---|---|---|
| `schema_version` | `1` | yes | |
| `command_id` | UUID (lowercase) | yes | Unique per command; echoed in every event about it |
| `action` | `"irrigate"` | yes | The only action in v1 |
| `zone` | string | yes | |
| `duration_s` | integer 1-900 | yes | Seconds the valve stays open (max 15 min) |
| `issued_at` | UTC timestamp | yes | |
| `expires_at` | UTC timestamp | yes | Must be later than `issued_at` |

There is no `device_id` field: the target is the device in the topic.

```json
{
  "schema_version": 1,
  "command_id": "3f6c2a1e-8b4d-4c7a-9e21-5d0b7f9a1c34",
  "action": "irrigate",
  "zone": "bed-1",
  "duration_s": 120,
  "issued_at": "2026-11-19T10:30:00Z",
  "expires_at": "2026-11-19T10:35:00Z"
}
```

## events

Sent by the device for every command it receives.

| Field | Type | Required | Notes |
|---|---|---|---|
| `schema_version` | `1` | yes | |
| `command_id` | UUID | yes | Of the command the event is about |
| `type` | `irrigation_started` \| `irrigation_finished` \| `command_rejected` | yes | |
| `ts` | UTC timestamp | yes | When it happened |
| `duration_s` | integer 0-900 | in `irrigation_started` and `irrigation_finished` | Started: planned duration. Finished: seconds the valve was actually open (shorter if interrupted) |
| `reason` | `expired` \| `duplicate` \| `invalid` \| `busy` | only and always in `command_rejected` | |

Normal flow: `irrigation_started` → `irrigation_finished`. A rejected command produces a single
`command_rejected` and nothing else.

```json
{
  "schema_version": 1,
  "command_id": "3f6c2a1e-8b4d-4c7a-9e21-5d0b7f9a1c34",
  "type": "irrigation_finished",
  "ts": "2026-11-19T10:32:02Z",
  "duration_s": 120
}
```

```json
{
  "schema_version": 1,
  "command_id": "9a1b7c2d-0e3f-4a5b-8c6d-7e8f9a0b1c2d",
  "type": "command_rejected",
  "ts": "2026-11-19T10:31:00Z",
  "reason": "busy"
}
```

## metrics

Health of the node itself, sent periodically when enabled (`METRICS_INTERVAL_S` on the node).
They are not buffered while offline, so they never push readings out of the queue.

| Field | Type | Required | Notes |
|---|---|---|---|
| `schema_version` | `1` | yes | |
| `device_id` | string | yes | The topic wins if they differ |
| `ts` | UTC timestamp | yes | |
| `cpu_temp` | number -40-150 or `null` | no | °C |
| `cpu_usage` | number 0-100 or `null` | no | % of CPU time not idle |
| `load_1m` | number ≥ 0 or `null` | no | 1 minute load average |
| `mem_total_mb` | integer ≥ 0 or `null` | no | MiB |
| `mem_available_mb` | integer ≥ 0 or `null` | no | MiB |
| `disk_used_pct` | number 0-100 or `null` | no | Root filesystem |
| `uptime_s` | integer ≥ 0 or `null` | no | Since boot |

## Rules

1. **The topic's `device_id` wins.** IoT Core authenticates the device and only lets it publish on
   its own topics, so the `{device_id}` in the topic is trusted and the one in the payload is not.
   The IoT rule adds `device_id` (from the topic), `kind` (`readings` or `events`) and
   `received_at` (server time, ms since epoch) to the message it sends to SQS, overwriting any
   `device_id` in the payload.
2. **Expired commands are rejected.** If the device's clock is past `expires_at` when the command
   arrives, it does not irrigate and publishes `command_rejected` with `reason: expired`.
3. **Repeated commands are rejected.** QoS 1 can deliver the same message twice. The device
   remembers the `command_id`s it has seen (at least until they expire) and answers a repeat with
   `command_rejected`, `reason: duplicate`, without irrigating again.
4. **One command at a time per valve.** While a zone is being irrigated, a new command for the
   same zone is rejected with `reason: busy`; it is not queued. Different zones are independent.
5. **Invalid commands are rejected** with `reason: invalid` (fails the schema, unknown zone,
   `expires_at` not after `issued_at`...). If the payload is so broken that it has no valid
   `command_id`, the device cannot reference it, so it only logs it locally.
6. **Maximum payload: 8 KB** (8192 bytes of UTF-8 JSON). Producers must not send more and
   consumers may drop anything larger.
7. **Validate before sending and after receiving.** Producers validate against the schema;
   consumers validate too and treat a failing message as invalid (devices: rule 5; ingestion:
   leave it to the dead-letter queue / log it, never store it half-parsed).

Rule 6 and the `expires_at > issued_at` check cannot be expressed in JSON Schema;
`test_contracts.py` applies them on top of the schema, and producers/consumers must too.

## Decision API

The irrigation model (behavior tree + moisture forecaster, `ML/src/control`) is served over HTTP.
The decision service calls it once an hour per zone and turns the answer into `commands`.

```
POST /v1/decisions
Content-Type: application/json          body: decision_request.schema.json
→ 200 application/json                  body: decision_response.schema.json

GET  /healthz                           {"status": "ok", "version": ...}; used by the container health check
GET  /v1/openapi.yaml                   decision_api.openapi.yaml
```

The service is `ML/src/service`, packaged by `ML/Dockerfile` and run by the server stack as the
`decision-api` container on **port 8080**: `http://decision-api:8080` from other containers,
`http://localhost:8080` through an SSM tunnel to the server (it is published on the server's
loopback only, like every port of the stack). Run it locally with `ML/run.sh api`.
`decision_api.openapi.yaml` is the full description (endpoints, statuses, examples) for tools such
as Swagger UI or code generators.

**Stateless.** The API keeps no memory between calls: every request carries the node's recent
history, and the same request gives the same decision (as long as the weather forecast it fetches
has not been updated). Retrying is always safe, and any instance can answer any request. What the
server looks up on its own:

| From | What |
|---|---|
| `garden.toml` | the zone: soil, crop and sowing date, area, valve flow |
| `devices.toml` | per device: the zone it is in and its probe calibration (raw ADC → volumetric θ) |
| Open-Meteo (cached) | rain, rain probability and ET₀ forecast for the zone's location; past rain |

### Request

| Field | Type | Required | Notes |
|---|---|---|---|
| `schema_version` | `1` | yes | |
| `zone` | string | yes | Must exist in `garden.toml` |
| `device_id` | string | yes | Selects the probe calibration |
| `decide_at` | UTC timestamp | yes | The instant to decide for; normally now |
| `readings` | array, 1-1000 | yes | The node's readings before `decide_at` (any order), each `{ts, soil_moisture_raw, soil_moisture?, light?, air_temp?, air_humidity?}` as in `readings` |
| `valve_openings` | array, 0-500 | yes | `{started_at, duration_s ≤ 900}` per opening in the same window, from `irrigation_started` / `irrigation_finished`; `[]` when the valve did not open |

- Send **the last 72 h** of readings (864 at the node's 5-minute rate, about 120 KB). The model
  needs the history, not only the latest value: a θ jump in a dry hour is a probe fault, a probe
  stuck for 72 h is a fault, and after 48 h without good readings the failsafe may give a
  conservative dose. With less history these checks see less; the response warns `short_window`.
- `valve_openings` is required, even when empty. Without it the model cannot tell a bed that is
  dry from one whose last dose is still soaking in, and would water twice.
- `air_temp` (the DHT11's digital reading, already in °C) feeds the **frost guard**: when the
  newest air temperature of the last 3 h is at or below 2 °C the decision is a hold, rain or not,
  so water does not freeze on the plants or in the lines. The DHT11 reads 0-50 °C with ±2 °C
  accuracy, hence the margin above 0 °C. Without an `air_temp` in the last 3 h the guard cannot
  act and the response warns `air_temp_unavailable`.
- `light` and `air_humidity` are accepted so callers can send readings as they are, but the
  current model does not use them; the response lists them in `model.ignored_inputs`. So is the
  Pi's `soil_moisture` (m³ of water in the whole bed, from the node's own calibration and bed
  size): the server converts `soil_moisture_raw` itself, with the probe calibration in `devices.toml`.

### Response

| Field | Type | Notes |
|---|---|---|
| `decided_at` | UTC timestamp | The request's `decide_at` |
| `valid_until` | UTC timestamp | Ask again after this (one hour later) |
| `irrigate` | boolean | True exactly when `schedule` has openings |
| `rule` | enum | `sensor fault`, `blind dose`, `frost guard`, `recently irrigated`, `emergency`, `at field capacity`, `rain expected`, `refill`, `no need` |
| `reason` | string | One sentence for people. Rain skips always contain "rain" (the Grafana water-savings panel looks for it) |
| `valve_s`, `water_l` | number | Total valve time (= sum of the schedule) and litres |
| `schedule` | array | `{start_at, duration_s 1-900}`: one command each, in order, never overlapping |
| `diagnostics` | object | θ used, θ_refill / θ_FC / θ_WP, probe status, the air temperature used, the forecast used, the predicted quantiles, the tree's path |
| `model` | object | `version` (→ `decisions.model_version`), `forecaster` (`bucket` or `quantile_forest`), `lookahead_h`, `ignored_inputs` |
| `warnings` | array | `{code, message}`; codes `forecast_unavailable`, `short_window`, `no_valve_openings`, `probe_fault`, `stale_reading`, `air_temp_unavailable` |

The schedule exists because one command opens the valve for at most 900 s (`commands`), and because
the soil can absorb water more slowly than the emitters deliver it: a long dose is cut into pulses
with a soak pause between them (cycle and soak). The caller sends each opening as a command at its
`start_at`. A device rejects a command while the valve is open (rule 4, `busy`), so the caller
sends the next opening only after `irrigation_finished` of the previous one, even if `start_at`
has passed.

### Errors

Errors are `application/problem+json` (RFC 9457): `{"type", "title", "status", "detail"}`.

| Status | When | Caller does |
|---|---|---|
| 400 | Body is not JSON or breaks the schema | Fix the request; do not irrigate |
| 404 | `zone` not configured with a valve, or `device_id` without a probe calibration | Fix the configuration; do not irrigate |
| 413 | Body over 256 KB | Send a shorter window |
| 415 | Body not sent as `application/json` | Fix the request; do not irrigate |
| 422 | Breaks a rule below | Fix the request; do not irrigate |
| 500 / 503 | The service failed | Retry later; do not irrigate meanwhile |

The weather forecast being unavailable is **not** an error: the model decides without it (it falls
back to the current reading, like a threshold controller) and warns `forecast_unavailable`.
A faulty probe is not an error either: it is a decision (`rule: sensor fault`, usually a hold).

### Rules the schema cannot express

Checked by `test_contracts.py`; the server answers 422 when a request breaks them.

1. Every `readings[].ts` and `valve_openings[].started_at` lies within the 72 h before `decide_at`
   (and not after it).
2. No two readings have the same `ts`.
3. `device_id` is installed in `zone` (`devices.toml`). Checked by the server only:
   `test_contracts.py` cannot know the configuration.
4. In a response, `irrigate` is true exactly when `schedule` is not empty, `valve_s` equals the sum
   of the schedule's `duration_s`, the schedule starts at or after `decided_at` and its openings do
   not overlap, and `valid_until` is later than `decided_at`.


## Changing the contract

1. Edit the schema and this README in the same PR.
2. Add a valid example for every new case and an invalid one for every new rule. Each invalid
   example must break exactly one rule (its name says which).
3. Breaking change → bump `schema_version` (`const`) and coordinate the rollout of devices and server.
4. Run the test:

   ```sh
   pip install -r docs/contracts/requirements.txt
   python -m unittest discover -s docs/contracts -p "test_*.py"
   ```

CI runs the same test whenever `docs/contracts/**` changes (`Python / contracts`, see
[`docs/ci.md`](../ci.md)).

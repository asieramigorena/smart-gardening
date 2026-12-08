# API

The system has two interfaces, both defined in
[`docs/contracts/`](https://github.com/asieramigorena/smart-gardening/blob/main/docs/contracts/README.md),
the source of truth: **if the code and the contract disagree, the code is wrong**.

- The **REST decision API**, described in OpenAPI 3.1:
  [`decision_api.openapi.yaml`](https://github.com/asieramigorena/smart-gardening/blob/main/docs/contracts/decision_api.openapi.yaml).
- The **MQTT messages** between the nodes and the cloud, described in JSON Schema draft 2020-12.

Every schema has valid and invalid example payloads in
[`docs/contracts/examples/`](https://github.com/asieramigorena/smart-gardening/tree/main/docs/contracts/examples),
and [`test_contracts.py`](https://github.com/asieramigorena/smart-gardening/blob/main/docs/contracts/test_contracts.py)
checks that every valid example passes and every invalid one fails (CI job `Python / contracts`).

## REST: the decision API

Served by [`ML/src/service/`](https://github.com/asieramigorena/smart-gardening/blob/main/ML/src/service/README.md)
on port 8080 (`http://decision-api:8080` inside the stack; `http://localhost:8080` through an SSM
tunnel). It has no authentication because it is not reachable from outside the server.

| Method | Path | Request | Response |
|---|---|---|---|
| `POST` | `/v1/decisions` | [`decision_request.schema.json`](https://github.com/asieramigorena/smart-gardening/blob/main/docs/contracts/decision_request.schema.json) | `200` [`decision_response.schema.json`](https://github.com/asieramigorena/smart-gardening/blob/main/docs/contracts/decision_response.schema.json) |
| `GET` | `/healthz` | — | `{"status": "ok", "version": "decision-1.0.0+bucket"}` |
| `GET` | `/v1/openapi.yaml` | — | The OpenAPI document |

The API is **stateless**: each request carries the node's last 72 h of readings and the zone's valve
openings, so the same request gives the same decision while the cached forecast is the same, and a
retry is always safe.

### Request

```json
{
  "schema_version": 1,
  "zone": "bed-1",
  "device_id": "pi-01",
  "decide_at": "2026-12-04T13:50:00Z",
  "readings": [
    { "ts": "2026-12-04T13:45:00Z", "soil_moisture_raw": 66, "air_temp": 9.5, "air_humidity": 81.0, "light": 35.0 }
  ],
  "valve_openings": [
    { "started_at": "2026-12-03T08:00:00Z", "duration_s": 900 }
  ]
}
```

`readings` (1-1000) and `valve_openings` (0-500, required even when empty) must lie in the 72 h
before `decide_at`; reading timestamps must be unique.

### Response

| Field | Meaning |
|---|---|
| `irrigate` | Water or hold |
| `rule`, `reason` | Which rule of the behavior tree decided, and one sentence for people (see [Decision model](Decision-model#the-behavior-tree)) |
| `valve_s`, `water_l` | Total valve time and litres |
| `schedule` | Openings `{start_at, duration_s ≤ 900}`, in order, never overlapping; empty when holding |
| `valid_until` | One hour after `decided_at`; do not start acting after it |
| `diagnostics` | θ and thresholds, probe health, air temperature, forecast used, predicted quantiles, the tree's path |
| `model` | `version`, `forecaster`, `lookahead_h`, `ignored_inputs` |
| `warnings` | `forecast_unavailable`, `short_window`, `no_valve_openings`, `probe_fault`, `stale_reading`, `air_temp_unavailable` |

### Errors

`application/problem+json` (RFC 9457). `400` breaks the schema, `404` zone or device not configured,
`413` body over 256 KB, `415` not JSON, `422` breaks a cross-field rule (window, duplicate `ts`,
device in another zone), `500` bug. In every error case the caller does not irrigate.

### Try it

```sh
curl -s localhost:8080/healthz
curl -s -X POST localhost:8080/v1/decisions -H 'Content-Type: application/json' \
  --data-binary @docs/contracts/examples/valid/decision_request-full-window.json
```

Run it locally with `ML/run.sh api`. To browse it, open the OpenAPI file in Swagger UI, Redocly or an
editor extension.

## MQTT: node ↔ cloud

| Topic | Direction | Publisher → subscriber | Schema |
|---|---|---|---|
| `smart-gardening/{device_id}/readings` | device → cloud | Pi → IoT rule → SQS → ingest | [`readings`](https://github.com/asieramigorena/smart-gardening/blob/main/docs/contracts/readings.schema.json) |
| `smart-gardening/{device_id}/commands` | cloud → device | decision service (or e2e check) → Pi | [`commands`](https://github.com/asieramigorena/smart-gardening/blob/main/docs/contracts/commands.schema.json) |
| `smart-gardening/{device_id}/events` | device → cloud | Pi → IoT rule → SQS → ingest | [`events`](https://github.com/asieramigorena/smart-gardening/blob/main/docs/contracts/events.schema.json) |
| `smart-gardening/{device_id}/metrics` | device → cloud | Pi → IoT rule → SQS → ingest | [`metrics`](https://github.com/asieramigorena/smart-gardening/blob/main/docs/contracts/metrics.schema.json) |

Common rules:

- `{device_id}` is the IoT thing name and MQTT client ID; the IoT policy only lets a device use its
  own topics, so **the topic's device id wins** over any `device_id` in the payload.
- QoS 1 everywhere, so consumers tolerate duplicates: readings are unique by `(device_id, ts)`,
  commands and events by `command_id`.
- `schema_version` is `1`; unknown fields are rejected; timestamps are UTC with a trailing `Z`.
- A failing sensor is sent as `null`, never as a made-up value.
- Payloads are at most 8 KB.

### readings

```json
{ "schema_version": 1, "device_id": "pi-01", "zone": "bed-1", "ts": "2026-11-19T10:15:00Z",
  "soil_moisture_raw": 2310, "soil_moisture": 0.166, "air_temp": 14.2, "air_humidity": 63.0, "light": 72 }
```

### commands

```json
{ "schema_version": 1, "command_id": "3f6c2a1e-8b4d-4c7a-9e21-5d0b7f9a1c34", "action": "irrigate",
  "zone": "bed-1", "duration_s": 120, "issued_at": "2026-11-19T10:30:00Z", "expires_at": "2026-11-19T10:35:00Z" }
```

`duration_s` is 1-900. The device rejects a command that is expired, repeated, invalid, or arrives
while it is already irrigating (`command_rejected` with `expired`, `duplicate`, `invalid`, `busy`).

### events

```json
{ "schema_version": 1, "command_id": "3f6c2a1e-8b4d-4c7a-9e21-5d0b7f9a1c34",
  "type": "irrigation_finished", "ts": "2026-11-19T10:32:02Z", "duration_s": 120 }
```

Normal flow: `irrigation_started` → `irrigation_finished` (seconds actually open). A rejection is a
single `command_rejected` with its `reason`.

### metrics

```json
{ "schema_version": 1, "device_id": "pi-01", "ts": "2026-12-08T10:15:00Z", "cpu_temp": 48.3,
  "cpu_usage": 3.2, "load_1m": 0.11, "mem_total_mb": 8063, "mem_available_mb": 7410,
  "disk_used_pct": 21.4, "uptime_s": 86400 }
```

## What the topic rule adds

The IoT topic rule forwards `readings`, `events` and `metrics` to SQS with three extra fields:
`device_id` (from the topic), `kind` (`readings`, `events` or `metrics`) and `received_at` (IoT
Core's time, ms since epoch). The ingestion service removes them before validating the rest against
the schema.

## Changing a contract

1. Edit the schema and `docs/contracts/README.md` in the same pull request.
2. Add a valid example for each new case and an invalid one for each new rule.
3. For a breaking change, bump `schema_version` and coordinate the rollout of nodes and server.
4. `python -m unittest discover -s docs/contracts -p "test_*.py"`.

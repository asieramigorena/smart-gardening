# Decision API

The irrigation model over HTTP. A caller sends a node's recent readings and the valve openings of
its zone; the API answers whether to water, how much, and when to open the valve.

- **Port:** 8080
- **Contract:** [`docs/contracts/decision_api.openapi.yaml`](../../../docs/contracts/decision_api.openapi.yaml)
  (OpenAPI 3.1), which references
  [`decision_request.schema.json`](../../../docs/contracts/decision_request.schema.json) and
  [`decision_response.schema.json`](../../../docs/contracts/decision_response.schema.json).
- **Stateless:** it has no database and needs no AWS access. Each request carries everything the
  decision needs. Only the weather is kept between requests, in an in-memory cache refreshed
  hourly. Outbound HTTPS to Open-Meteo is the API's only network dependency.
- **Image:** `smart-gardening/decision-api`, built from [`ML/Dockerfile`](../../Dockerfile). It
  runs as a non-root user on a read-only filesystem and uses about 65 MB of RAM.

## Contents

1. [Deploying](#deploying)
2. [Configuration](#configuration)
3. [Endpoints](#endpoints)
4. [How a decision is made](#how-a-decision-is-made)
5. [Running it locally](#running-it-locally)
6. [Troubleshooting](#troubleshooting)

---

## Deploying

The API is the `decision-api` service of the server stack
([`infra/server/docker-compose.yml`](../../../infra/server/docker-compose.yml)). It is deployed
on the EC2 instance together with the rest of the stack: there is no separate AWS resource to
create.

### First deployment, or an update

Run this in an SSM shell on the server (`aws ssm start-session --target <instance_id>`):

```sh
sudo /opt/smart-gardening/repo/infra/server/scripts/deploy.sh <branch>
```

`deploy.sh` fast-forwards the clone to the branch, refreshes `/opt/smart-gardening/.env` from SSM,
and runs `docker compose up -d --build`. Compose then:

1. Builds the image from `ML/Dockerfile` with the repository root as the build context. The
   image needs `ML/src`, `ML/config` and `docs/contracts`;
   [`ML/Dockerfile.dockerignore`](../../Dockerfile.dockerignore) sends only those, so no `.env`,
   data or notebooks reach the image.
2. Starts the container with `restart: unless-stopped`, a 192 MB memory limit, a read-only root
   filesystem, a `tmpfs` on `/tmp`, every capability dropped, and `no-new-privileges`.
3. Marks it `healthy` once `GET /healthz` answers. The image's `HEALTHCHECK` calls it every 30 s.

The API does not depend on PostgreSQL or the other services, so it starts on its own.

### Checking the deployment

On the server:

```sh
cd /opt/smart-gardening/repo/infra/server
alias dc='sudo docker compose --env-file /opt/smart-gardening/.env'
dc ps decision-api                 # STATUS: Up … (healthy)
dc logs --tail=20 decision-api     # "decision API decision-1.0.0+bucket listening on 0.0.0.0:8080"
curl -s localhost:8080/healthz     # {"status": "ok", "version": "decision-1.0.0+bucket"}
```

From a laptop, the port is published only on the server's loopback, like every port of the
stack, so reach it through an SSM tunnel:

```sh
aws ssm start-session --target <instance_id> --document-name AWS-StartPortForwardingSession \
  --parameters '{"portNumber":["8080"],"localPortNumber":["8080"]}'

# in another terminal
curl -s localhost:8080/healthz
curl -s -X POST localhost:8080/v1/decisions -H 'Content-Type: application/json' \
  --data-binary @docs/contracts/examples/valid/decision_request-full-window.json
```

### Who calls it

| Caller | Address |
|---|---|
| Containers of the stack (the planned decision service) | `http://decision-api:8080` on the `smart-gardening-backend` network |
| A laptop, through the SSM tunnel | `http://localhost:8080` |
| The internet | not reachable: the security group opens no port and the API has no authentication |

Keep it that way. The API has no authentication because it can only be reached from inside the
instance. If it ever needs to be public, put it behind an authenticating proxy or API Gateway
first.

### Rolling back

Deploy the previous commit's branch (or `git -C /opt/smart-gardening/repo checkout <commit>`
followed by `dc up -d --build decision-api`). The API keeps no state, so nothing needs
migrating.

---

## Configuration

### Site configuration: mounted, reloaded on change (no rebuild, no restart)

| File | What it sets |
|---|---|
| [`garden.toml`](../../../garden.toml) | Each zone: location (for the weather), soil, crop and sowing date, area, valve flow; and site soil types (`[soils.<key>]`) |
| [`devices.toml`](../../../devices.toml) | Each node: the zone it is installed in, and its probe calibration (raw ADC → volumetric θ) |

These two files are **not in the image**. The container reads them from `/config`
(`ML_SITE_CONFIG_DIR`), where compose mounts the repository root read-only (both files sit at the
root). The folder is mounted, not the two files, because a file mount keeps showing the old file
once `git pull` replaces it. Before each request the API checks whether a file's content changed
(hash) and reloads it, so a merged change is live as soon as the server pulls it (`deploy.sh main`).
The API needs no rebuild and no restart.

- **A broken edit** (bad TOML, θ_FC above θ_sat, an unknown soil…) is logged as
  `ERROR decision-api.site: … changed but is invalid, keeping the previous version`. The API keeps
  answering with the last good version until the file is fixed.
- **Without the mount** the API refuses to start: `cannot start: /config/garden.toml not found`.
- **A new soil type** needs no code change. Define it in `garden.toml` and point a zone at it:

  ```toml
  [soils.bed2_silt_mix]           # a key of its own: the built-in keys (loam, clay…) cannot be redefined
  name = "Bed 2 silty mix"
  theta_sat = 0.42                # m³/m³, 0 < theta_wp < theta_fc < theta_sat < 1
  theta_fc = 0.24
  theta_wp = 0.14
  ksat_mm_h = 8.0
  intake_rate_mm_h = 10.0

  [zones.bed-2]
  soil = { texture = "bed2_silt_mix" }
  # …
  ```

Run the image by hand, from the repository root, with `docker run -v "$PWD:/config:ro" -p 8080:8080 smart-gardening/decision-api`.

### Baked into the image (changing them needs a redeploy)

| File | What it sets |
|---|---|
| [`ML/config/config.toml`](../../config/config.toml) | Open-Meteo URLs |
| [`metadata/service.json`](metadata/service.json) | Port, routes, limits (72 h window, 256 KB body), staleness thresholds, weather cache, reason and warning texts |

> [!WARNING]
> The calibrations of `pi-01` and `pi-02` in `devices.toml` are **provisional** air/water
> calibrations (`pi-01` raw 0–2030, `pi-02` raw 0–2317 → θ 0.0–1.0), and the `bed-1` and `bed-2` zones in `garden.toml` copy the lettuce
> bed's assumptions. Calibrate the probe in the
> bed's soil (the procedure is in the file's header) and set the real bed before trusting a dose.

### Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `API_PORT` | `8080` | Port to listen on inside the container |
| `API_HOST` | `0.0.0.0` | Interface to listen on |
| `LOG_LEVEL` | `INFO` | `DEBUG` also logs every HTTP request line. In compose, set `DECISION_API_LOG_LEVEL` in the `.env` |
| `CONTRACTS_DIR` | `docs/contracts` of the repository | Where the JSON Schemas and the OpenAPI document are read from |

To change the published port, edit the `ports` mapping in `docker-compose.yml`
(`127.0.0.1:<host port>:8080`). The other containers keep using `decision-api:8080`.

---

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/v1/decisions` | A node's recent readings → an irrigation decision |
| `GET` | `/healthz` | Liveness, used by the container health check |
| `GET` | `/v1/openapi.yaml` | The OpenAPI description of this API |

Every response carries `Cache-Control: no-store`. Errors are `application/problem+json`
([RFC 9457](https://www.rfc-editor.org/rfc/rfc9457)).

### `POST /v1/decisions`

Decides for one zone at one instant (`decide_at`, normally now). Send
`Content-Type: application/json`; the body may be up to 256 KB, which is enough for 72 h of
5-minute readings (about 100 KB).

#### Request

```json
{
  "schema_version": 1,
  "zone": "bed-1",
  "device_id": "pi-01",
  "decide_at": "2026-12-04T13:50:00Z",
  "readings": [
    { "ts": "2026-12-04T13:45:00Z", "soil_moisture_raw": 66, "air_temp": 9.5, "air_humidity": 81.0, "light": 35.0 },
    { "ts": "2026-12-04T13:40:00Z", "soil_moisture_raw": 67, "air_temp": 9.6, "air_humidity": 80.0, "light": 34.0 }
  ],
  "valve_openings": [
    { "started_at": "2026-12-03T08:00:00Z", "duration_s": 900 }
  ]
}
```

| Field | Required | Meaning |
|---|---|---|
| `schema_version` | yes | Always `1` |
| `zone` | yes | Zone to decide for; must be in `garden.toml` |
| `device_id` | yes | Node that took the readings; must be in `devices.toml` and installed in `zone` |
| `decide_at` | yes | UTC instant of the decision, ending in `Z` |
| `readings` | yes | 1 to 1000 readings, in any order, as the node published them. Every `ts` is unique, at or before `decide_at`, and at most 72 h before it |
| `readings[].soil_moisture_raw` | yes (may be `null`) | Raw 12-bit ADC count (0–4095); `null` when the probe failed. The API converts it to θ with the device's calibration |
| `readings[].air_temp` | no | DHT11 air temperature, °C. Used by the frost guard |
| `readings[].soil_moisture`, `light`, `air_humidity` | no | Accepted but not used by this model version (see `model.ignored_inputs` in the response) |
| `valve_openings` | yes (may be `[]`) | Openings of this zone in the same window: `started_at` from `irrigation_started` and `duration_s` (≤ 900) from `irrigation_finished`, or the planned duration of an opening still running |

Send the **full 72 h**. Shorter windows work, but they get a `short_window` warning, and the API
can then neither detect a stuck probe nor tell how long it has been down. Send the openings too:
without them the API cannot know the bed was just watered, and it may water it twice.

#### Response `200`

```json
{
  "schema_version": 1,
  "zone": "bed-1",
  "device_id": "pi-01",
  "decided_at": "2026-12-04T13:50:00Z",
  "valid_until": "2026-12-04T14:50:00Z",
  "irrigate": true,
  "rule": "refill",
  "reason": "θ is forecast to drop below θ_refill (0.191) within 24 h and the rain forecast does not cover the dose: refill 80 % of the deficit (31.2 L in 6 openings).",
  "valve_s": 3740,
  "water_l": 31.2,
  "schedule": [
    { "start_at": "2026-12-04T13:50:00Z", "duration_s": 900 },
    { "start_at": "2026-12-04T14:05:00Z", "duration_s": 900 },
    { "start_at": "2026-12-04T14:20:00Z", "duration_s": 70 },
    { "start_at": "2026-12-04T15:06:10Z", "duration_s": 900 },
    { "start_at": "2026-12-04T15:21:10Z", "duration_s": 900 },
    { "start_at": "2026-12-04T15:36:10Z", "duration_s": 70 }
  ],
  "diagnostics": { "theta_rz": 0.183, "theta_refill": 0.191, "...": "..." },
  "model": { "version": "decision-1.0.0+bucket", "forecaster": "bucket", "lookahead_h": 24, "ignored_inputs": ["light", "air_humidity"] },
  "warnings": [{ "code": "no_valve_openings", "message": "No valve openings in the window: if the valve did open, the bed may be watered twice." }]
}
```

| Field | Meaning |
|---|---|
| `irrigate` | `true` to water; `false` to hold |
| `rule` | Which branch of the behavior tree decided (table below) |
| `reason` | One sentence for people: logs, the `decisions` table, Grafana. Rain holds always contain the word "rain" |
| `valve_s`, `water_l` | Total valve time and water of the decision; `0` when holding. `valve_s` is the sum of the schedule's durations |
| `schedule` | The openings to command, in order. Each is at most 900 s (the node's command limit), and the openings never overlap. Empty when holding. Pauses between groups let the water soak in instead of running off |
| `valid_until` | One hour after `decided_at`. Do not act on a decision after this; ask again |
| `diagnostics` | What the decision saw: θ now and the thresholds (`theta_rz`, `theta_refill`, `theta_fc`, `theta_wp`), the probe's health, `air_temp_c`, hours since the last good reading and since the last opening, the forecast summary, θ predictions at 6/24/48 h (`q10`, `q50`), and the full trace of the behavior tree |
| `model` | The model version (store it with the decision), the forecaster, the look-ahead, and the inputs it ignored |
| `warnings` | Problems that did not stop the decision (table below). Log them; none of them needs a retry |

**Rules**, in the order the tree tries them:

| `rule` | `irrigate` | When |
|---|---|---|
| `frost guard` | false | The newest air temperature of the last 3 h is ≤ 2 °C (DHT11 accuracy is ±2 °C) |
| `sensor fault` | false | No good probe reading in the last 2 h (missing, stuck or out of range) |
| `blind dose` | true | The probe has been down for over 48 h and the water balance says the bed is dry: a conservative dose |
| `recently irrigated` | false | The valve opened less than 6 h ago |
| `emergency` | true | θ is near the wilting point: refill to field capacity, rain or not |
| `at field capacity` | false | θ is at or above field capacity |
| `rain expected` | false | The bed will need water within 24 h, but the forecast rain covers the dose |
| `refill` | true | θ is forecast to drop below θ_refill within 24 h and the rain does not cover the dose |
| `no need` | false | θ stays above θ_refill for the next 24 h |

**Warnings:**

| `code` | Meaning |
|---|---|
| `forecast_unavailable` | Open-Meteo did not answer (and there was no cached forecast); the decision used the current reading alone |
| `short_window` | The readings cover less than 72 h |
| `no_valve_openings` | `valve_openings` was empty |
| `probe_fault` | The probe failed the quality checks; the message names the flags |
| `stale_reading` | The newest reading is over 2 h old |
| `air_temp_unavailable` | No `air_temp` in the last 3 h, so the frost guard could not act |

The same request always gives the same decision while the weather cache holds the same forecast.

#### Errors

```json
{
  "type": "https://github.com/asieramigorena/smart-gardening/docs/contracts/README.md#errors",
  "title": "Request breaks the schema",
  "status": 400,
  "detail": "(body): 'zone' is a required property"
}
```

| Status | When | What the caller should do |
|---|---|---|
| `400` | The body is not JSON, or it breaks `decision_request.schema.json`; `detail` lists up to 10 violations | Fix the request. Do not irrigate |
| `404` | Unknown path, `zone` not configured, or `device_id` without a calibration | Fix the configuration. Do not irrigate |
| `413` | Body over 256 KB | Send a shorter window |
| `415` | `Content-Type` is not `application/json` | Fix the request |
| `422` | Valid JSON that cannot be decided on: a reading or opening outside the 72 h window or after `decide_at`, two readings with the same `ts`, or a device installed in another zone | Fix the request. Do not irrigate |
| `500` | A bug. The traceback is in the container log | Do not irrigate; retry at the next hourly run |

**When in doubt, do not irrigate.** A missed hour costs nothing; watering on a bad decision can
flood the bed.

### `GET /healthz`

```json
{ "status": "ok", "version": "decision-1.0.0+bucket" }
```

`200` while the process is serving. It does not call Open-Meteo: the API works without a
forecast, so a weather outage must not mark the container unhealthy.

### `GET /v1/openapi.yaml`

Returns `docs/contracts/decision_api.openapi.yaml` as `application/yaml`. The relative `$ref`s to
the two JSON Schemas resolve against the repository, not against this URL. To browse the API,
open the file from the repository in Swagger UI, Redocly, or the VS Code OpenAPI extension.

---

## How a decision is made

1. **Validate** the body against the schema and the cross-field rules (400 / 422).
2. **Look up** the zone in `garden.toml` and the device's calibration in `devices.toml` (404 / 422).
3. **Rebuild the history:** convert raw counts to θ with the calibration, resample them hourly,
   and run the same quality checks as the training pipeline (missing, stuck, out of range,
   implausible jumps).
4. **Fetch the weather** for the zone's location from Open-Meteo (last 3 days and next 3 days),
   or take it from the cache. The cache is keyed by location rounded to 0.01° and kept for 1 h. If
   Open-Meteo fails, the API uses the cached forecast if there is one; otherwise it decides
   without a forecast and warns.
5. **Forecast θ** at 6, 24 and 48 h with the FAO-56 bucket model, and estimate the deficit from
   the water balance when the probe is down.
6. **Run the behavior tree** (`ML/src/control/controller.py`) and split the dose into openings of
   at most 900 s.
7. **Check the response** against `decision_response.schema.json` before sending it. A breach is
   a bug and returns 500 rather than a malformed decision.

| Module | Role |
|---|---|
| [`api.py`](api.py) | HTTP server, routing, problem+json errors, SIGTERM handling |
| [`decisions.py`](decisions.py) | `DecisionService`: steps 2, 5, 6 and the response |
| [`history.py`](history.py) | `NodeHistory`: step 3 |
| [`weather.py`](weather.py) | `WeatherCache`, `WeatherWindow`: step 4 |
| [`devices.py`](devices.py) | `Devices`, `ProbeCalibration`: reads `devices.toml` |
| [`contract.py`](contract.py) | `Contract`: steps 1 and 7 |

---

## Running it locally

```sh
ML/run.sh api              # http://localhost:8080 from the .venv (API_PORT=9000 ML/run.sh api to change)
ML/run.sh api-image        # build the image smart-gardening/decision-api:local

# the image, with the server's restrictions
docker run --rm -p 127.0.0.1:8080:8080 --read-only --tmpfs /tmp --cap-drop ALL \
  --security-opt no-new-privileges:true --memory 192m smart-gardening/decision-api:local
```

In VS Code: the **ML: decision API** task, or **ML: decision API** under Run and Debug. Breakpoints
in `ML/src/service` and `ML/src/control` hit on every `POST /v1/decisions`.

Tests ([`ML/tests/test_service.py`](../../tests/test_service.py)) use a fake weather source, so
they need no network:

```sh
.venv/bin/python -m unittest discover -s ML/tests -k Service
./dev.sh test contracts    # the schemas and their examples, with CI's pinned versions
uvx --from openapi-spec-validator openapi-spec-validator docs/contracts/decision_api.openapi.yaml
```

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Container `unhealthy` or restarting | Startup failed: `/config` not mounted, or `garden.toml` / `devices.toml` broken at start | `dc logs decision-api`; fix the file or the mount and `dc up -d decision-api` |
| A change to `garden.toml` / `devices.toml` has no effect | The edit is invalid, so the previous version is kept | `dc logs decision-api \| grep decision-api.site`; fix the file (no restart needed) |
| `Exited (137)` | Out of memory (limit 192 MB) | Check `docker stats`; raise `memory` in `docker-compose.yml` |
| Every decision warns `forecast_unavailable` | No outbound HTTPS from the instance, or Open-Meteo is down | `dc exec decision-api python -c "import urllib.request; urllib.request.urlopen('https://api.open-meteo.com')"` |
| Every decision is `sensor fault` | The probe sends `null`, a constant value, or readings over 2 h old | Check the node; look at `diagnostics` and the `probe_fault` warning's flags |
| Doses look too large or too small | The calibration or the zone settings are wrong | Calibrate the probe; check `area_m2` and the valve flow in `garden.toml` |
| `404` for a zone that exists | The server has not pulled the change yet, or the edit is invalid (see above) | `deploy.sh main`; check the log |
| `422` "Device in another zone" | The caller sent the wrong `zone` for the node | Send the zone from `devices.toml` |

The container logs one line per decision:

```
INFO decision-api: decision zone=bed-1 device=pi-01 rule='refill' valve_s=3740 in 232 ms
```

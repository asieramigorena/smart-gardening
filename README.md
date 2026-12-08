# Smart Gardening

Smart irrigation for the course challenge **"IoT for Reconnecting with Nature"**. A Raspberry Pi in
each garden bed measures soil moisture, light, air temperature and air humidity. A server combines
those readings with the weather forecast from [Open-Meteo](https://open-meteo.com) and decides, every
hour, **whether and how much to water each bed**, then tells the Pi to open its valve. Grafana shows
the garden (moisture, weather, decisions, water used and saved) and the health of the nodes.

The wiki has the long version of every section below:
[Architecture](https://github.com/asieramigorena/smart-gardening/wiki/Architecture),
[Hardware](https://github.com/asieramigorena/smart-gardening/wiki/Hardware),
[Decision model](https://github.com/asieramigorena/smart-gardening/wiki/Decision-model),
[Design decisions](https://github.com/asieramigorena/smart-gardening/wiki/Design-decisions),
[Tooling and CI](https://github.com/asieramigorena/smart-gardening/wiki/Tooling-and-CI).
The wiki pages are kept in this repository under [`docs/wiki/`](docs/wiki/Home.md).

## Contents

- [Architecture](#architecture)
- [Hardware](#hardware)
- [Data flow and formats](#data-flow-and-formats)
- [How a decision is made](#how-a-decision-is-made)
- [Why it is built this way](#why-it-is-built-this-way)
- [Repository structure](#repository-structure)
- [Quick start](#quick-start)
- [Course requirements](#course-requirements)
- [Team](#team)
- [Development setup](#development-setup) and [CI](#ci)

## Architecture

```mermaid
flowchart LR
    subgraph Garden["Garden: one Raspberry Pi 5 per bed"]
        S["Sensors<br/>soil moisture, light, DHT11"] --> N["node service<br/>(systemd)"]
        N --> V["Valve<br/>(LED in the MVP)"]
    end

    subgraph AWS["AWS (eu-south-2), all created by Terraform"]
        IOT["AWS IoT Core<br/>MQTT broker, X.509 per device"]
        RULE["IoT topic rule"]
        Q["SQS smart-gardening-ingest"]
        DLQ["SQS dead-letter queue"]
        subgraph EC2["EC2 instance: Docker Compose"]
            ING["ingest"]
            DB[("PostgreSQL 17")]
            DEC["decision service"]
            API["decision API (ML)<br/>REST, OpenAPI"]
            GRA["Grafana"]
        end
    end

    OM["Open-Meteo<br/>weather forecast"]

    N -- "readings, events, metrics<br/>MQTT/TLS :8883" --> IOT
    IOT --> RULE --> Q --> ING --> DB
    RULE -. errors .-> DLQ
    ING -. invalid .-> DLQ
    DEC -- "72 h of readings" --> API
    API --> OM
    DB --> DEC
    DEC -- "decisions" --> DB
    DEC -- "commands (iot:Publish)" --> IOT
    IOT -- "commands" --> N
    DB --> GRA

    CI["GitHub Actions CI<br/>lint, tests, contracts,<br/>terraform, gitleaks"] -. checks .-> AWS
```

| Component | Folder | What it does |
|---|---|---|
| **Node** | [`node/`](node/README.md) | Python service on each Raspberry Pi, run by systemd. Reads the sensors every 5 minutes, publishes JSON readings to AWS IoT Core over MQTT/TLS with the device's own X.509 certificate, executes irrigation commands (opens the valve for `duration_s` and closes it on a local timer) and reports what happened as events. Optionally publishes its own health (CPU, RAM, disk). |
| **AWS IoT Core** | [`infra/main/iot.tf`](infra/main/iot.tf) | Managed MQTT broker. One thing, certificate and policy per Pi: each device can only connect with its own name and only use its own topics. A topic rule forwards readings, events and metrics to SQS, adding the device id from the topic. |
| **SQS queues** | [`infra/main/queue.tf`](infra/main/queue.tf) | Buffer between IoT Core and the database (4-day retention), with a dead-letter queue for messages that break the contract or fail 5 times. |
| **Ingest** | [`DB/ingest/`](DB/README.md#ingestion-service-dbingest) | Long-polls SQS, validates every message against the JSON Schemas in `docs/contracts`, and writes readings, events and node metrics to PostgreSQL. Invalid messages go to the DLQ with the reason. |
| **PostgreSQL** | [`DB/`](DB/README.md) | Zones, devices, readings, decisions, irrigation events and node metrics. Schema managed with dbmate migrations, applied on every deploy. |
| **Decision service** | [`decision/`](decision/README.md) | Every hour, for each node: reads its last 72 h of readings and valve openings, asks the decision API, stores the decision and sends the schedule to the Pi as MQTT commands, one opening at a time. |
| **Decision API (ML)** | [`ML/src/service/`](ML/src/service/README.md) | The irrigation model behind a stateless REST API on port 8080, described in OpenAPI 3.1. Converts raw probe counts to soil water content, fetches the forecast from Open-Meteo, runs the behavior tree and returns the decision and the valve schedule. |
| **Grafana** | [`infra/server/grafana/`](infra/server/README.md#grafana) | Two dashboards provisioned from files: **Smart gardening** (moisture, weather, decisions, irrigation, water saved) and **Node health** (CPU, RAM, disk, uptime of each Pi). |
| **Server** | [`infra/server/`](infra/server/README.md) | One EC2 instance with no inbound ports, running everything above in Docker Compose. Reached only through AWS SSM Session Manager. Daily database backups to S3. |
| **Terraform** | [`infra/`](infra/README.md) | Every AWS resource: EC2, IAM, IoT Core, SQS, SSM parameters, S3 buckets. State in S3. |
| **CI** | [`.github/workflows/`](.github/workflows/python.yml), [`docs/ci.md`](docs/ci.md) | Lint, unit tests of every component, contract tests, Terraform checks and secret scanning on every pull request. |

## Hardware

Each node is a **Raspberry Pi 5** with a **Grove Base Hat**. The analogue ports are read through the
hat's ADC over I2C (address `0x08`, or `0x04` on older hats). Pins and channels come from
[`node/src/gardening_node/sensors.py`](node/src/gardening_node/sensors.py).

| Device | Kind | Grove port / pin | Measures | Unit sent |
|---|---|---|---|---|
| Soil moisture sensor | Analogue, through the hat's 12-bit ADC (I2C) | `A0` (ADC channel 0) | Soil water | Raw ADC count `0-4095` (`soil_moisture_raw`), plus m³ of water in the bed (`soil_moisture`) from the probe calibration |
| Light sensor | Analogue, through the hat's ADC (I2C) | `A2` (ADC channel 2) | Ambient light | `%` of the sensor range (`light`) |
| DHT11 temperature and humidity sensor | Digital, single-wire protocol on one GPIO | `D5` (BCM 5) | Air temperature and relative humidity | `°C` (`air_temp`), `%` (`air_humidity`) |
| LED (actuator) | Digital GPIO output | `D16` (BCM 16) | **Simulates the irrigation valve in the MVP**: on while the valve is open | — |

The DHT11 is decoded in [`dht.py`](node/src/gardening_node/dht.py) by timestamping the line's edges
with `lgpio` on the Pi 5's `pinctrl-rp1` GPIO chip. Wiring, calibration of the soil probe and the
conversion to m³ are in [`node/README.md`](node/README.md#hardware-wiring) and the
[Hardware](https://github.com/asieramigorena/smart-gardening/wiki/Hardware) wiki page.

## Data flow and formats

Every message is **JSON** and is described by a JSON Schema (draft 2020-12) in
[`docs/contracts/`](docs/contracts/README.md), the single source of truth shared by the node, the
ingestion service, the decision service and the decision API. CI checks the schemas against valid
and invalid examples.

| MQTT topic | Direction | Schema | Content |
|---|---|---|---|
| `smart-gardening/{device_id}/readings` | Pi → cloud | [`readings.schema.json`](docs/contracts/readings.schema.json) | One sensor reading (every 5 min by default) |
| `smart-gardening/{device_id}/commands` | cloud → Pi | [`commands.schema.json`](docs/contracts/commands.schema.json) | `irrigate` for `duration_s` (1-900 s), with an expiry time |
| `smart-gardening/{device_id}/events` | Pi → cloud | [`events.schema.json`](docs/contracts/events.schema.json) | `irrigation_started`, `irrigation_finished` or `command_rejected` (`expired`, `duplicate`, `invalid`, `busy`) |
| `smart-gardening/{device_id}/metrics` | Pi → cloud | [`metrics.schema.json`](docs/contracts/metrics.schema.json) | Node health: CPU temperature and usage, load, RAM, disk, uptime |

All topics use QoS 1; consumers deduplicate by `(device_id, ts)` or `command_id`.

The decision model is a **REST API**: `POST /v1/decisions` (a node's recent readings → decision and
valve schedule), `GET /healthz` and `GET /v1/openapi.yaml`. It is documented in
[`docs/contracts/decision_api.openapi.yaml`](docs/contracts/decision_api.openapi.yaml) (OpenAPI 3.1),
which references [`decision_request.schema.json`](docs/contracts/decision_request.schema.json) and
[`decision_response.schema.json`](docs/contracts/decision_response.schema.json).

A reading:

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

## How a decision is made

Every hour the decision service sends each node's last 72 h of readings and valve openings to the
decision API. The API converts the raw probe counts to volumetric water content θ with the probe's
calibration (`devices.toml`), checks the probe's health (missing, stuck, out of range, impossible
jumps), fetches the rain and evapotranspiration forecast for the bed from Open-Meteo, and projects
θ 6, 24 and 48 h ahead with a FAO-56 water-balance ("bucket") forecaster. A **behavior tree** then
picks the first rule that applies: `frost guard`, `sensor fault`, `blind dose`, `recently irrigated`,
`emergency`, `at field capacity`, `rain expected`, `refill` or `no need`. When it waters, the dose
is split into **openings of at most 15 minutes** with soak pauses between groups, so the soil can
absorb it. Details: [Decision model](https://github.com/asieramigorena/smart-gardening/wiki/Decision-model)
and [`ML/src/service/README.md`](ML/src/service/README.md#how-a-decision-is-made).

## Why it is built this way

One line each; the full reasoning (context, alternatives, trade-offs) is on the
[Design decisions](https://github.com/asieramigorena/smart-gardening/wiki/Design-decisions) and
[Tooling and CI](https://github.com/asieramigorena/smart-gardening/wiki/Tooling-and-CI) wiki pages.

- **AWS IoT Core with one X.509 certificate per Pi** → each device has its own identity and can only use its own topics, and the server needs no open port for a broker.
- **SQS between IoT Core and the database** → readings wait in the queue while the database or ingestion is down, and broken messages land in a dead-letter queue with the reason.
- **PostgreSQL** → zones, devices, decisions and events are relational, and the time series fit in the same database; dbmate migrations keep the schema in git.
- **JSON Schema contracts in `docs/contracts`** → the node, the ingestion service, the decision service and the API validate the same messages, and CI tests the schemas.
- **The ML model behind its own REST API (OpenAPI)** → the model is stateless and testable on its own, and the decision service only depends on the contract, not on the ML code.
- **Behavior tree + forecaster instead of a fixed threshold** → every decision names the rule that made it, rain can cancel a dose, and sensor faults do not cause watering.
- **Dashboards and site configuration as files** → Grafana dashboards are provisioned from the repo, and `garden.toml` / `devices.toml` are reloaded by the API without a rebuild.
- **Terraform, SSM Session Manager, secrets in SSM Parameter Store** → the whole AWS setup is reproducible, nothing is open to the internet, and no secret is in git.
- **Docker Compose on one EC2 instance** → enough for a few beds, cheap and simple to operate.
- **Pinned versions, CI on every PR, gitleaks** → a change upstream cannot break the build silently and secrets are blocked before they are pushed.

## Repository structure

```
.github/        CI workflows (lint, tests, contracts, terraform, gitleaks) and Dependabot
DB/             PostgreSQL migrations (dbmate) and the SQS -> PostgreSQL ingestion service
ML/             irrigation model: data pipeline, behavior tree, decision API, notebooks, ML dashboard
decision/       decision service: calls the decision API every hour and sends commands to the nodes
docs/           message contracts (JSON Schema, OpenAPI), CI, development guide, demo runbook, wiki pages
infra/          Terraform for AWS (bootstrap, main) and the server's Docker Compose stack and scripts
node/           Raspberry Pi node: sensors, MQTT publisher, irrigation commands, systemd setup
tools/          device simulator, end-to-end check, node -> server -> ML calibration check
garden.toml     site configuration: zones (location, soil, crop, valve flow), read by the decision API
devices.toml    per-device probe calibration and zone, read by the decision API
dev.sh          local development: setup, lint, tests, local services
```

## Quick start

| Goal | Where |
|---|---|
| Set up a Raspberry Pi node | [`node/README.md`](node/README.md#installation-and-provisioning), summary in [Node setup](https://github.com/asieramigorena/smart-gardening/wiki/Node-setup) |
| Create the AWS infrastructure | [`infra/README.md`](infra/README.md#deploying) |
| Deploy or update the server | [`infra/server/README.md`](infra/server/README.md#first-deployment) |
| Open Grafana | [`infra/server/README.md`](infra/server/README.md#opening-grafana-from-your-laptop) (SSM tunnel to port 3000) |
| Check the whole chain | [`tools/e2e_check/README.md`](tools/e2e_check/README.md) |
| Run the demo | [`docs/runbooks/demo.md`](docs/runbooks/demo.md) |
| Add a node (Pi + bed) | [`infra/README.md`](infra/README.md#adding-a-node) |
| Work on the code locally | [`docs/development.md`](docs/development.md) |

## Course requirements

| Requirement | Where it is |
|---|---|
| Sensors of three kinds | Analogue through an ADC over I2C (soil moisture `A0`, light `A2`) and digital GPIO (DHT11 `D5`): [`sensors.py`](node/src/gardening_node/sensors.py), [`dht.py`](node/src/gardening_node/dht.py) |
| Actuator | LED on `D16` simulating the irrigation valve, driven by MQTT commands: [`irrigation.py`](node/src/gardening_node/irrigation.py) |
| Storage and visualisation | PostgreSQL ([`DB/`](DB/README.md)) and Grafana dashboards ([`infra/server/grafana/dashboards/`](infra/server/grafana/dashboards/smart-gardening.json)) |
| JSON | Every MQTT message and the REST API, with JSON Schemas: [`docs/contracts/`](docs/contracts/README.md) |
| Extra frameworks and tools | AWS IoT Core, SQS, Docker Compose, Terraform, dbmate, Grafana, paho-mqtt, GitHub Actions, pre-commit, mise |
| Another visualisation library | ML dashboard with d3 and uPlot: [`ML/dashboard/`](ML/dashboard/README.md) |
| AI | Behavior-tree irrigation controller with a soil-moisture forecaster; research notebooks with quantile regression forests: [`ML/src/control/`](ML/src/control/controller.py), [`ML/notebooks/`](ML/notebooks/baselines.ipynb) |
| REST API with OpenAPI | Decision API: [`ML/src/service/`](ML/src/service/README.md), [`decision_api.openapi.yaml`](docs/contracts/decision_api.openapi.yaml) |
| MQTT | Node ↔ AWS IoT Core over MQTT/TLS, QoS 1: [`publisher.py`](node/src/gardening_node/publisher.py), [`docs/contracts`](docs/contracts/README.md#topics) |
| systemd, shell scripts, threads, logs | systemd unit written by [`node/setup.sh`](node/setup.sh); shell scripts [`node/provision.sh`](node/provision.sh), [`deploy.sh`](infra/server/scripts/deploy.sh), [`backup.sh`](infra/server/scripts/backup.sh) with a systemd timer; threads for the valve timer ([`irrigation.py`](node/src/gardening_node/irrigation.py)) and one schedule per zone ([`schedule.py`](decision/decision/schedule.py)); logs in journald on the Pi and JSON lines on the server |
| Raspberry Pi status | Node health metrics (CPU temperature and usage, load, RAM, disk, uptime): [`metrics.py`](node/src/gardening_node/metrics.py), Grafana "Node health" |
| Third-party API | Open-Meteo forecast and previous-runs APIs: [`ML/src/connectors/open_meteo.py`](ML/src/connectors/open_meteo.py), [`weather.py`](ML/src/service/weather.py) |
| Docker | Server stack: [`infra/server/docker-compose.yml`](infra/server/docker-compose.yml); Dockerfiles in `DB/ingest/`, `decision/`, `ML/` |
| CI | GitHub Actions: [`.github/workflows/`](.github/workflows/python.yml), [`docs/ci.md`](docs/ci.md) |
| Terraform | [`infra/bootstrap/`](infra/bootstrap/main.tf), [`infra/main/`](infra/main/server.tf) |

## Team

From the git history (commits and merged pull requests), by main area; most areas also have
smaller commits from other members.

| Member | Built |
|---|---|
| **Andrei** (Vasile Andrei Popan) | AWS infrastructure in Terraform, the server's Docker Compose stack and scripts, the database schema and migrations, the ingestion service, the message contracts, the decision service, CI and repository hardening, the simulator, the end-to-end check, the demo runbook and the onboarding of the second node |
| **Asier** (Asier Amigorena) | The Raspberry Pi node: sensor check, DHT11 reader, MQTT publishing to IoT Core, configuration and clock checks, irrigation commands and events, node health metrics and their Grafana dashboard |
| **Diego** (Diego Revilla) | The irrigation model: dataset pipeline (USCRN, Open-Meteo), training set, behavior tree and forecaster, the decision API, the ML dashboard, the calibration check and `dev.sh` |
| **Sara** (Sara Papaianni) | Grafana: the service and its provisioning, the "Smart gardening" dashboard (water in the bed, device status, irrigation marks), the local dev stack and its sample data |

---

## Development setup

For the full local environment (virtualenvs, local CI, Docker services, debugging),
see [docs/development.md](docs/development.md): `./dev.sh setup`, then `./dev.sh doctor`.

Install the git hooks once after cloning (runs gitleaks and `terraform fmt` on every commit):

    pipx install pre-commit
    pre-commit install

`pipx` installs pre-commit in an isolated environment and keeps it on your `PATH`.
On recent Debian/Ubuntu, a plain `pip install` outside a virtualenv is blocked (PEP 668).

If a hook fails, the commit is aborted: remove the secret (or run `terraform fmt`) and commit again.
A secret that reaches a pushed commit stays in the git history and must be revoked, so do not
bypass the hooks with `git commit --no-verify`.

Create your local environment file in the repository root and fill in any secrets:

    cp .env.example .env

`.env` holds secrets, so it is git-ignored and never committed. `.env.example` is its committed
template: it lists every variable the code needs, with public values filled in and secrets left
empty. When you add a new variable, add it to `.env.example` too.

### Raspberry Pi node

Raspberry Pi 5 + Grove Base Hat. Wiring: soil moisture on A0, light on A2, DHT11 on D5, LED on D16.

1. Add the device to `var.devices` in `infra/` and apply (creates its IoT thing and certificate).
2. On the Pi: `git clone` this repository, then `cd smart-gardening/node && ./setup.sh`.
   It installs the packages, enables I2C (reboot and run it again if asked) and creates `node/.venv`.
3. From your laptop, with the `smart-gardening` AWS profile:
   `node/provision.sh <pi-host> <device-id> <zone>` (e.g. `pi-01 bed-1`).
4. On the Pi: `./setup.sh` again. It starts the `smart-gardening-node` service, which publishes
   one reading every 5 minutes (`READ_INTERVAL_S`, default 300 s).

Check it with `./run.sh -m gardening_node.check_sensors` (sensors) and
`journalctl -u smart-gardening-node -f` (service).

## CI

Every pull request to `dev` or `main` runs these checks; all must pass before merging:

- `Security / gitleaks`: no secrets in the new commits (also catches anything that skipped the pre-commit hook)
- `Python / lint`: ruff on `node/`, `ML/`, `DB/`, `decision/`, `tools/` and `docs/contracts/` (real errors only, no style)
- `Python / contracts`, `Python / ingest`, `Python / decision`, `Python / node`, `Python / ml`: unit tests of each component, run when its files change
- `Infra / terraform`: fmt, validate and tflint on `infra/`

Dependabot opens a weekly PR against `main` to update the GitHub Actions versions; review and merge it like any other PR.

Details, design decisions and how to run the checks locally: [docs/ci.md](docs/ci.md).

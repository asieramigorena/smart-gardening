# Architecture

The system has three places where code runs: the **Raspberry Pi nodes** in the garden, **AWS
managed services** (IoT Core, SQS, SSM, S3), and **one EC2 server** running the rest in Docker
Compose. Everything in AWS is created by Terraform.

```mermaid
flowchart LR
    subgraph Garden["Garden: one Raspberry Pi 5 per bed"]
        S["Sensors<br/>soil moisture A0, light A2, DHT11 D5"] --> N["node service<br/>(systemd)"]
        N --> V["Valve: LED on D16"]
    end

    subgraph AWS["AWS eu-south-2 (Terraform)"]
        IOT["AWS IoT Core<br/>thing + X.509 cert + policy per Pi"]
        RULE["topic rule<br/>smart_gardening_ingest"]
        Q["SQS smart-gardening-ingest"]
        DLQ["SQS smart-gardening-ingest-dlq"]
        SSM["SSM Parameter Store<br/>passwords, certificates, URLs"]
        S3["S3: Terraform state, DB backups"]
        subgraph EC2["EC2 smart-gardening-server (no inbound ports)"]
            ING["ingest"]
            DB[("PostgreSQL 17")]
            MIG["migrate (dbmate)"]
            DEC["decision"]
            API["decision-api :8080"]
            GRA["grafana :3000"]
        end
    end
    OM["Open-Meteo"]
    LAPTOP["Team laptop<br/>SSM Session Manager"]

    N -- "readings / events / metrics<br/>MQTT over TLS :8883, QoS 1" --> IOT
    IOT --> RULE -- "+ device_id, kind, received_at" --> Q
    RULE -. "delivery errors" .-> DLQ
    Q --> ING --> DB
    ING -. "invalid / failed 5x" .-> DLQ
    MIG --> DB
    DB -- "72 h readings, openings" --> DEC
    DEC -- "POST /v1/decisions" --> API -- "forecast" --> OM
    DEC -- "decisions" --> DB
    DEC -- "iot:Publish commands" --> IOT -- "commands" --> N
    DB --> GRA
    SSM -.-> EC2
    EC2 -. "pg_dump daily" .-> S3
    LAPTOP -. "shell and port forwarding" .-> EC2
```

## Data flows

**Readings (every 5 minutes).** The node reads the sensors, builds a JSON message, validates it
against `readings.schema.json` and publishes it to `smart-gardening/<device>/readings` with QoS 1.
IoT Core's topic rule adds `device_id` (from the topic, so a device cannot pretend to be another
one), `kind` and `received_at`, and sends it to SQS. The ingestion service long-polls the queue,
validates the message again and inserts it into `readings`. Duplicates are ignored by
`UNIQUE (device_id, ts)`.

**Decisions (every hour).** The decision service reads each node's last 72 h of readings and its
zone's valve openings, and calls `POST /v1/decisions` on the decision API. The API fetches the
forecast from Open-Meteo (cached for an hour), runs the model and answers with a decision and a
valve schedule. The service stores the decision in `decisions`, even when it is "do not water".

**Commands and events.** For each opening of the schedule, the decision service publishes an
`irrigate` command (at most 900 s, with an expiry time) to `smart-gardening/<device>/commands`. The
node opens the valve, closes it on its own timer, and publishes `irrigation_started` and
`irrigation_finished` (or `command_rejected` with a reason) on `.../events`. The service waits for
`irrigation_finished` before it sends the next opening. Events go through the same rule, queue and
ingestion path into `irrigation_events`.

**Node health (optional).** With `METRICS_INTERVAL_S` set, the node also publishes CPU
temperature and usage, load, RAM, disk and uptime on `.../metrics`, stored in `device_metrics` and
shown in the Grafana "Node health" dashboard.

## Components and why each one exists

| Component | Code | What it does | Why it exists |
|---|---|---|---|
| Node service | [`node/`](https://github.com/asieramigorena/smart-gardening/blob/main/node/README.md) | Reads sensors, publishes readings and metrics, executes commands | The only piece that touches the hardware. It knows the wiring and nothing about decisions, so the model can change without touching the Pis. |
| AWS IoT Core | [`infra/main/iot.tf`](https://github.com/asieramigorena/smart-gardening/blob/main/infra/main/iot.tf) | MQTT broker with per-device certificates and policies | Authenticates each Pi and limits it to its own topics; no broker to run or expose. See [Design decisions](Design-decisions#aws-iot-core-and-mqtt-with-a-certificate-per-pi). |
| SQS + DLQ | [`infra/main/queue.tf`](https://github.com/asieramigorena/smart-gardening/blob/main/infra/main/queue.tf) | Buffer between IoT Core and the server | Nothing is lost while the server or the database restarts (4-day retention); bad messages are kept with their reason. See [Design decisions](Design-decisions#sqs-between-iot-core-and-the-database). |
| Ingest | [`DB/ingest/`](https://github.com/asieramigorena/smart-gardening/tree/main/DB/ingest) | SQS → PostgreSQL, with contract validation | Only one writer for device data, which validates everything before it is stored. |
| PostgreSQL | [`DB/`](https://github.com/asieramigorena/smart-gardening/blob/main/DB/README.md) | Readings, events, decisions, metrics, zones, devices | One place for all the data; Grafana and the decision service read it. |
| Decision service | [`decision/`](https://github.com/asieramigorena/smart-gardening/blob/main/decision/README.md) | Hourly loop: data → API → `decisions` → commands | Owns the side effects (database writes, MQTT publishing, timing of openings), so the model can stay stateless. |
| Decision API | [`ML/src/service/`](https://github.com/asieramigorena/smart-gardening/blob/main/ML/src/service/README.md) | The model over REST, OpenAPI 3.1 | Isolates the ML code and its dependencies behind a contract. See [Decision model](Decision-model). |
| Grafana | [`infra/server/grafana/`](https://github.com/asieramigorena/smart-gardening/tree/main/infra/server/grafana) | Dashboards from files in the repo | Visualisation for the garden and the nodes. See [Dashboards](Dashboards). |
| Server stack | [`infra/server/`](https://github.com/asieramigorena/smart-gardening/blob/main/infra/server/README.md) | Compose file, deploy, secrets and backup scripts | One command (`deploy.sh main`) deploys everything. |
| Terraform | [`infra/`](https://github.com/asieramigorena/smart-gardening/blob/main/infra/README.md) | Every AWS resource | Reproducible infrastructure, reviewed in pull requests. See [Server and AWS](Server-and-AWS). |
| Contracts | [`docs/contracts/`](https://github.com/asieramigorena/smart-gardening/blob/main/docs/contracts/README.md) | JSON Schemas and OpenAPI | The agreement between all the pieces above. See [API](API). |
| Tools | [`tools/`](https://github.com/asieramigorena/smart-gardening/tree/main/tools) | Simulator, end-to-end check, calibration check | Test the chain without a Pi, check it before a demo, check that the node and the model agree on soil moisture. See [Tooling and CI](Tooling-and-CI). |

## How the code is structured

```
node/src/gardening_node/   scheduler.py (main loop), sensors.py + dht.py (hardware), publisher.py (MQTT),
                           irrigation.py (commands, valve timer), metrics.py (Pi health), contract.py, config.py
DB/migrations/             dbmate SQL migrations: roles, tables, seed zones and devices, device_metrics
DB/ingest/ingest/          worker.py (SQS loop), messages.py + contract.py (validation), store.py (SQL)
decision/decision/         service.py (loop), request.py, api.py (HTTP client), schedule.py (one thread
                           per zone), commands.py (IoT publisher), store.py, contract.py
ML/src/                    connectors/ (Open-Meteo, USCRN), garden/ (soils, plants, zones), training/,
                           control/ (behavior tree, controller, forecaster), service/ (decision API)
ML/dashboard/              ML dashboard (d3, uPlot) and its local server
infra/bootstrap/           S3 bucket for the Terraform state
infra/main/                EC2, IAM, IoT Core, SQS, SSM parameters, backups bucket
infra/server/              docker-compose.yml, Grafana provisioning and dashboards, deploy/backup scripts
docs/contracts/            JSON Schemas, OpenAPI, examples, test_contracts.py
tools/                     simulator/, e2e_check/, calibration/
```

The repository is a monorepo: every component is in one place so a contract change and the code
that implements it are reviewed in the same pull request (inferred).

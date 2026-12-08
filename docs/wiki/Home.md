# Smart Gardening

Smart irrigation for the course challenge **"IoT for Reconnecting with Nature"**. A Raspberry Pi in
each garden bed measures soil moisture, light, air temperature and air humidity and sends the
readings to AWS over MQTT. Every hour a server combines them with the weather forecast from
Open-Meteo and decides whether and how much to water each bed; the Pi then opens its valve
(an LED in the MVP). Grafana shows the garden and the health of the nodes.

Source code: <https://github.com/asieramigorena/smart-gardening>. The repository's
[README](https://github.com/asieramigorena/smart-gardening/blob/main/README.md) has the summary, the
course requirements map and the team.

## Pages

| Page | What it covers |
|---|---|
| [Architecture](Architecture) | The components, how data flows between them, and why each one exists |
| [Hardware](Hardware) | Sensors and actuator, wiring, pins, probe calibration |
| [Node setup](Node-setup) | Installing and provisioning a Raspberry Pi node |
| [Server and AWS](Server-and-AWS) | Terraform resources, the EC2 server and its Docker Compose stack |
| [Decision model](Decision-model) | How the irrigation decision is made: forecaster, behavior tree, pulses |
| [Dashboards](Dashboards) | Grafana "Smart gardening" and "Node health", and the ML dashboard |
| [API](API) | The REST decision API (OpenAPI) and the MQTT message contracts |
| [Operations](Operations) | Deploying, the end-to-end check, the demo runbook |
| [Design decisions](Design-decisions) | Each important choice: context, decision, why, alternatives, trade-offs |
| [Tooling and CI](Tooling-and-CI) | CI workflows, Dependabot, linters, local tools, Git workflow |

## The system in one picture

```mermaid
flowchart LR
    Pi["Raspberry Pi node<br/>sensors + valve"] -- "MQTT/TLS readings, events, metrics" --> IoT["AWS IoT Core"]
    IoT -- "topic rule" --> SQS["SQS (+ DLQ)"] --> Ingest["ingest"] --> DB[("PostgreSQL")]
    DB --> Decision["decision service"] -- "POST /v1/decisions" --> API["decision API (ML)"]
    API -- "forecast" --> OM["Open-Meteo"]
    Decision -- "commands" --> IoT -- "commands" --> Pi
    DB --> Grafana["Grafana"]
```

## Where the details live

The wiki summarises and explains; the detailed, always-current instructions are the READMEs next to
the code:
[node](https://github.com/asieramigorena/smart-gardening/blob/main/node/README.md),
[database and ingestion](https://github.com/asieramigorena/smart-gardening/blob/main/DB/README.md),
[infrastructure](https://github.com/asieramigorena/smart-gardening/blob/main/infra/README.md),
[server stack](https://github.com/asieramigorena/smart-gardening/blob/main/infra/server/README.md),
[decision service](https://github.com/asieramigorena/smart-gardening/blob/main/decision/README.md),
[decision API](https://github.com/asieramigorena/smart-gardening/blob/main/ML/src/service/README.md),
[message contracts](https://github.com/asieramigorena/smart-gardening/blob/main/docs/contracts/README.md),
[CI](https://github.com/asieramigorena/smart-gardening/blob/main/docs/ci.md),
[development](https://github.com/asieramigorena/smart-gardening/blob/main/docs/development.md),
[demo runbook](https://github.com/asieramigorena/smart-gardening/blob/main/docs/runbooks/demo.md).

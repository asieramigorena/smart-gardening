# Dashboards

Two kinds of visualisation: **Grafana** on the server, for the live garden and the nodes, and the
**ML dashboard**, a local web app (d3 and uPlot) for exploring the model's data and decisions.

## Grafana

Grafana OSS 12.4 runs in the server's Compose stack. Its data source (PostgreSQL, read-only user
`grafana`) and both dashboards are **provisioned from files** in
[`infra/server/grafana/`](https://github.com/asieramigorena/smart-gardening/tree/main/infra/server/grafana),
so a fresh server shows them without any manual setup.

Open it from a laptop through an SSM tunnel (port 3000 is only on the server's loopback):

```sh
aws ssm start-session --target <instance_id> --document-name AWS-StartPortForwardingSession \
  --parameters '{"portNumber":["3000"],"localPortNumber":["3000"]}'
# http://localhost:3000, user admin, password in SSM /smart-gardening/grafana/admin_password
```

Both dashboards refresh every 30 s.

### "Smart gardening"

[`smart-gardening.json`](https://github.com/asieramigorena/smart-gardening/blob/main/infra/server/grafana/dashboards/smart-gardening.json).
Variables: `zone`, `device`, and `baseline_liters` (for the savings panel).

| Panel | Type | Shows |
|---|---|---|
| Water in the bed (m³) | Time series | `soil_moisture` per device, with **irrigation marks**: one blue band per `irrigation_finished` (one per pulse), labelled with its minutes, and the decision's litres on the first pulse |
| Soil moisture raw (ADC) | Time series | `soil_moisture_raw` (0-4095) |
| Air temperature, humidity & light | Time series | DHT11 and light sensor |
| Device status | Table | Every device, its last reading and age (red after 15 min or `never`), the last decision of its zone and hours since then (yellow from 1.5 h, red from 2 h) |
| Water savings (rain-skipped decisions) | Stat | Decisions skipped because of rain × `baseline_liters` (default 4.5 L, provisional) |
| Daily irrigation (liters & minutes) | Bar chart | From `irrigation_finished` events and the litres of their decisions |
| Irrigation decisions | Table | Time, zone, irrigate, **Rule** and **Reason** (split from `decisions.reason`), valve minutes, litres, **Model** version |
| Irrigation events | Table | `irrigation_started`, `irrigation_finished`, `command_rejected` with reasons |

Every query excludes the test-only zone `e2e-test` (`zone_id <> 'e2e-test'`), used by the
end-to-end check. Sensor columns are NULL when a sensor failed, so Grafana shows gaps rather than
made-up values. The m³ values are indicative while the probe calibration is provisional (see
[Hardware](Hardware#soil-probe-calibration)).

### "Node health"

[`node-health.json`](https://github.com/asieramigorena/smart-gardening/blob/main/infra/server/grafana/dashboards/node-health.json),
from the `device_metrics` table. Variable: `device`.

| Panel | Shows |
|---|---|
| Node status | Latest sample of each node |
| CPU temperature | °C |
| CPU usage | % of CPU time not idle |
| RAM available | MiB |
| Disk used | % of the root filesystem |
| Load average (1 min) | |
| Uptime | Since boot |

A node appears only once its metrics are enabled (`METRICS_INTERVAL_S`, see
[Node setup](Node-setup#enabling-node-health-metrics)).

### Editing a dashboard

1. Change it in the Grafana UI (the provisioning allows UI edits, but they live only in that
   Grafana until the file in the repository is updated).
2. Export the JSON (**Dashboard settings → JSON Model**).
3. Save it over the file in `infra/server/grafana/dashboards/` and open a pull request.

To work on panels without AWS, `docker compose -f infra/server/docker-compose.dev.yml up -d` starts
PostgreSQL, the migrations, sample data
([`dev-seed.sql`](https://github.com/asieramigorena/smart-gardening/blob/main/infra/server/grafana/dev-seed.sql))
and Grafana on `localhost:3000`. The seed covers the edge cases the panels must handle: a device
that never sent, a stale device, finished, rejected and never-executed commands, and `e2e-test`
readings that must not appear.

## ML dashboard

[`ML/dashboard/`](https://github.com/asieramigorena/smart-gardening/blob/main/ML/dashboard/README.md),
"Garden Water Atlas": a local web app built with **d3** and **uPlot**, served by a small Python
server on `http://localhost:8765`. It shows only what the prediction uses: the probes (or Bilbao's
modelled soil moisture from ERA5-Land), rain, ET₀, radiation and the forecasts as issued.

| Tab | Shows |
|---|---|
| Time series | Zoom-linked hourly panels per site |
| Cross-analysis | Scatter with lag, lag correlation, correlation matrix |
| Carpet | Hour of day against date |
| Forecast skill | Forecast as issued against observed, by lead time |
| Controller | The irrigation behavior tree run for one bed and hour, next to the threshold baseline, with what-ifs (override θ, last opening, probe outage) and a slider for every controller setting |

Run it (it downloads public data the first time):

```bash
ML/run.sh weather && ML/run.sh dataset && ML/run.sh dashboard-data
ML/run.sh dashboard            # http://localhost:8765
```

It is a development and explanation tool; it does not run on the server.

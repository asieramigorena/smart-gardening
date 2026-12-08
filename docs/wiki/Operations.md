# Operations

Day-to-day running of the system: deploying, checking that the whole chain works, and the demo.
Commands run from a laptop with the team AWS profile (`AWS_PROFILE=smart-gardening`, region
`eu-south-2`) unless they say "on the server" (an SSM shell) or "on the Pi". Find the instance id
with:

```sh
aws ec2 describe-instances \
  --filters Name=tag:Name,Values=smart-gardening-server Name=instance-state-name,Values=running \
  --query 'Reservations[].Instances[].InstanceId' --output text
```

## Deploying

| What changed | How to deploy |
|---|---|
| AWS resources (`infra/main`) | `terraform plan -out=tfplan` and `terraform apply tfplan` in `infra/main`; read the plan first ([`infra/README.md`](https://github.com/asieramigorena/smart-gardening/blob/main/infra/README.md#2-main)) |
| Server code, migrations, dashboards, Compose | On the server: `sudo /opt/smart-gardening/repo/infra/server/scripts/deploy.sh main` |
| `garden.toml` / `devices.toml` | Same `deploy.sh main`; the decision API reloads them without a restart (log line `reloaded /config/garden.toml`) |
| Node code | On the Pi: `cd ~/smart-gardening && git pull && cd node && ./setup.sh` |

`deploy.sh` fast-forwards the server's clone of the repository (it refuses if someone edited files
there), refreshes `/opt/smart-gardening/.env` from SSM, and runs `docker compose up -d --build`.
Messages that arrive while `ingest` restarts wait in SQS.

> `deploy.sh` starts the `decision` service even if it was stopped by hand. If a Pi is off or its
> probe is not calibrated, stop it again afterwards: `dc stop decision`.

On the server, the runbooks use this alias:

```sh
cd /opt/smart-gardening/repo/infra/server
alias dc='sudo docker compose --env-file /opt/smart-gardening/.env'
dc ps -a                       # state and health of every service
dc logs -f --tail=50 ingest    # JSON lines: stored, duplicate ignored, invalid message…
dc logs -f --tail=50 decision  # decision stored, command published, irrigation finished…
dc run --rm --no-deps decision --once --dry-run   # what it would decide now, without storing or sending
```

## End-to-end check

[`tools/e2e_check`](https://github.com/asieramigorena/smart-gardening/blob/main/tools/e2e_check/README.md)
checks the whole chain from a laptop in about 10 seconds and prints OK / WARN / FAIL / SKIP per step:

| Step | Checks |
|---|---|
| a | The server is running and online in SSM |
| b | Every registered device sent a reading in the last 15 minutes (each node on its own) |
| c | A test reading (device `e2e-check`, zone `e2e-test`) goes through IoT Core → SQS → ingest → PostgreSQL |
| d | With `--command`: a 10 s irrigation command reaches the Pi, which reports `irrigation_started` and `irrigation_finished` |
| e | The ingest queue and the DLQ (WARN if the DLQ is not empty) |
| f | The decision API's `/healthz`, through an SSM tunnel (SKIP without it) |
| g | The latest decision of each zone is less than 2 h old |

```sh
# tunnels in other terminals: PostgreSQL on 15432, optionally the API on 18080
aws ssm start-session --target <instance_id> --document-name AWS-StartPortForwardingSession \
  --parameters '{"portNumber":["5432"],"localPortNumber":["15432"]}'

python tools/e2e_check/e2e_check.py                                        # full check
python tools/e2e_check/e2e_check.py --skip-publish                         # read-only
python tools/e2e_check/e2e_check.py --command --device pi-01 --zone bed-1  # + 10 s of water
```

Exit code 0 when nothing failed. The database password and queue URLs are read from SSM at run time
and never printed.

## Demo runbook (summary)

The full runbook is
[`docs/runbooks/demo.md`](https://github.com/asieramigorena/smart-gardening/blob/main/docs/runbooks/demo.md).

**The day before and one hour before:** both Pis running and their clocks synchronised; the stack
healthy (`dc ps -a`); the decision API healthy; a decision in the last hour; latest readings fresh;
Grafana opens; the DLQ is empty; `e2e_check.py` and a `--command` for each node return `RESULT: OK`.

**During the demo:**

1. Architecture in one minute (no open ports; access only through SSM).
2. The two Pis and their sensors, with the node logs.
3. Live data in Grafana: water the pot or cover the light sensor and watch the next reading arrive.
4. The full cycle: reading → decision (and its rule) → command → LED → events, in Grafana and the
   `decision` logs. `decision --once --dry-run` shows a decision on demand.
5. Irrigation on demand with `e2e_check.py --command` if no decision waters during the demo.
6. Robustness: `simulate.py --invalid` sends a message that breaks the contract; it ends in the DLQ
   with its reason, not in the database.
7. `e2e_check.py` → `RESULT: OK`.

**Plan B:**

| Problem | What to do |
|---|---|
| A Pi is offline | Quick fixes (power, network, restart the service); otherwise run the simulator as that node (`simulate.py --device pi-01 --zone bed-1 --count 0 --interval 30`), say the data is simulated, and stop `decision` meanwhile |
| Messages in the DLQ | Look at their `error` attribute; fix the producer and purge, or replay messages that failed for a database reason |
| Ingestion down | `dc logs ingest postgres`, `dc restart ingest`, or redeploy; nothing is lost, messages wait 4 days in SQS |
| Grafana does not open | Reopen the tunnel or use another local port; `dc restart grafana`; or show the data with `psql` as the read-only `grafana` user |
| No irrigation decision | It may have decided not to water (check the rule); send a manual command with `e2e_check.py --command` |

## Keeping the decision service safe

Keep `decision` stopped (`dc stop decision`) while a Pi is off or its probe is not calibrated.
Without good probe readings the API answers `sensor fault`, and after 48 h it may answer `blind dose`
(a dose from the weather alone): commands would go to a Pi that is not listening, or water a bed on a
guess. When the Pi is back and calibrated: `dc run --rm --no-deps decision --once --dry-run`, check
the result, then `dc start decision`.

## Backups and the dead-letter queue

- Database backups: daily `pg_dump` to S3 at 03:00 UTC, kept 14 days; restore procedure in
  [`infra/server/README.md`](https://github.com/asieramigorena/smart-gardening/blob/main/infra/server/README.md#restoring-a-backup).
- DLQ: messages rejected by ingest carry an `error` attribute (not replayable); messages that failed
  5 times for a database reason can be replayed through IoT Core with the script in
  [`infra/server/README.md`](https://github.com/asieramigorena/smart-gardening/blob/main/infra/server/README.md#dead-letter-queue).

## Adding a node

Four steps: a migration for the zone and device, the device in Terraform's `var.devices`,
`provision.sh` + calibration on the Pi, and the zone and device in `garden.toml` / `devices.toml`.
One node per zone. Checklist:
[Adding a node](https://github.com/asieramigorena/smart-gardening/blob/main/infra/README.md#adding-a-node).

# Demo runbook (v1.0, week of 14 December)

What to check before the demo, what to show and in which order, and what to do when something
breaks in front of the audience. Every command runs **from a laptop** with the team AWS profile
unless it says "on the server" (an SSM shell, see [`infra/README.md`](../../infra/README.md#3-open-a-shell-on-the-server))
or "on the Pi".

```sh
export AWS_PROFILE=smart-gardening AWS_REGION=eu-south-2
python -m venv .venv && . .venv/bin/activate
pip install -r tools/e2e_check/requirements.txt -r tools/simulator/requirements.txt

# Instance ID, used below as <instance_id>
INSTANCE=$(aws ec2 describe-instances \
  --filters Name=tag:Name,Values=smart-gardening-server Name=instance-state-name,Values=running \
  --query 'Reservations[].Instances[].InstanceId' --output text)
```

On the server, the commands use this alias:

```sh
cd /opt/smart-gardening/repo/infra/server
alias dc='sudo docker compose --env-file /opt/smart-gardening/.env'
```

## The two nodes

| Node | Zone | Notes |
|---|---|---|
| `pi-01` | `bed-1` (Bed 1) | The first node |
| `pi-02` | `bed-2` (Bed 2) | Added for the demo: migration `20261205180000_add_bed2_pi02.sql`, `var.devices`, provisioned with `node/provision.sh <ssh-host> pi-02 bed-2`, registered in `garden.toml` / `devices.toml` with its own provisional air/water calibration (`raw_dry = 0`, `raw_wet = 2317`, measured on 2026-12-10) (see [Adding a node](../../infra/README.md#adding-a-node)) |

Every per-node command below has a `pi-02` / `bed-2` twin: **always pass both `--device` and
`--zone`**, and keep them paired (`pi-02` only ever with `bed-2`). A command for the wrong zone is
rejected by the Pi or, for the simulator, stores readings in the wrong bed.

## Tunnels

Nothing on the server is reachable from the Internet; PostgreSQL and Grafana are reached through
SSM port forwarding. Keep one terminal open per tunnel.

```sh
# PostgreSQL -> localhost:15432 (not 5432, so it never collides with a PostgreSQL on the laptop)
aws ssm start-session --target "$INSTANCE" --document-name AWS-StartPortForwardingSession \
  --parameters '{"portNumber":["5432"],"localPortNumber":["15432"]}'

# Grafana -> http://localhost:3000 (user admin)
aws ssm start-session --target "$INSTANCE" --document-name AWS-StartPortForwardingSession \
  --parameters '{"portNumber":["3000"],"localPortNumber":["3000"]}'

# Decision API -> localhost:18080 (optional: step f of the end-to-end check)
aws ssm start-session --target "$INSTANCE" --document-name AWS-StartPortForwardingSession \
  --parameters '{"portNumber":["8080"],"localPortNumber":["18080"]}'

# Grafana admin password
aws ssm get-parameter --name /smart-gardening/grafana/admin_password --with-decryption \
  --query Parameter.Value --output text
```

15432 and 18080 are the end-to-end check's default ports. If you have to use other ones, pass
`--db-port` / `--api-port`.

## The end-to-end check

[`tools/e2e_check`](../../tools/e2e_check/README.md) checks the whole chain in about 10 s and
prints OK / WARN / FAIL / SKIP per step: server online in SSM (a), latest reading per device (b),
a test reading through IoT Core → SQS → ingestion → PostgreSQL (c), (optionally) an irrigation
command and its events (d), the queues (e), the decision API's health through its tunnel (f; SKIP
without the tunnel), and the latest decision of each zone (g; WARN if older than 2 h). Exit
code 0 = no failures.

```sh
python tools/e2e_check/e2e_check.py                 # full check (publishes a test reading)
python tools/e2e_check/e2e_check.py --skip-publish  # read-only
python tools/e2e_check/e2e_check.py --command --device pi-01 --zone bed-1   # + 10 s irrigation of bed-1
python tools/e2e_check/e2e_check.py --command --device pi-02 --zone bed-2   # + 10 s irrigation of bed-2
```

Step b checks each node on its own: it fails naming the node that is stale or has never sent
(e.g. `1 of 2 devices stale: pi-02 1h 00m ago`), even if the other one is fresh.

The test reading is sent as device `e2e-check` in zone `e2e-test`, a test-only zone with no
valve, so it never mixes with `bed-1`. Grafana panels and the decision service must exclude
that zone (see [`DB/README.md`](../../DB/README.md)); if a panel shows `e2e-test`, add
`zone_id <> 'e2e-test'` to its query.

## Before the demo

Do the whole list **the day before** (time to fix things) and again **one hour before**.

| # | Check | How | Expected |
|---|---|---|---|
| 1 | Both Pis powered, online and running the node | On each Pi: `systemctl status smart-gardening-node`, `journalctl -u smart-gardening-node -n 20` | `active (running)`, a reading published every interval, no errors |
| 2 | Pi clocks in sync | On each Pi: `timedatectl` | `System clock synchronized: yes`. If not: `sudo systemctl restart systemd-timesyncd` and check again after a minute. A wrong clock makes readings land in the wrong place in Grafana and makes commands arrive already expired |
| 3 | Server stack healthy | On the server: `dc ps -a` | `postgres`, `ingest`, `decision-api` and `decision` `(healthy)`, `grafana` up, `migrate` and `db-roles` `Exited (0)`. `decision` may be stopped on purpose: see [Decision service: start order](#decision-service-start-order) |
| 3a | Decision API healthy | On the server: `curl -s localhost:8080/healthz`; from the laptop, `e2e_check.py --skip-publish` step f (with the 18080 tunnel) | `{"status": "ok", "version": "decision-…"}` / step f OK |
| 3b | Decision service running and deciding | On the server: `dc ps decision`, `dc logs --tail=20 decision`; `e2e_check.py --skip-publish` step g | `Up … (healthy)`; a `decision stored` line in the last hour; step g OK. SQL below |
| 4 | Latest reading of each node is recent | `e2e_check.py --skip-publish` step b | OK (`2 devices fresh`); `pi-01` and `pi-02` each a few minutes old at most. A FAIL names the stale node. Each line also warns if that device's clock is off |
| 5 | Grafana opens | Grafana tunnel, browse to `http://localhost:3000`, log in | Dashboard with data from the last hour |
| 6 | DLQ empty | `e2e_check.py` step e | OK (`DLQ 0`). Otherwise see [Messages in the DLQ](#messages-in-the-dlq) |
| 7 | Whole chain green | `e2e_check.py`, then `--command --device pi-01 --zone bed-1` and `--command --device pi-02 --zone bed-2` (10 s of water each) | `RESULT: OK`, exit code 0, each time |
| 8 | Laptop ready | Session Manager plugin installed, AWS profile works (`aws sts get-caller-identity`), repo on `main` or the demo branch, virtualenv active | |

Latest decision of each zone (PostgreSQL tunnel, `psql` as in [Grafana does not open](#grafana-does-not-open)):

```sql
SELECT DISTINCT ON (zone_id) zone_id, decided_at, now() - decided_at AS age,
       irrigate, duration_s, water_l, reason, model_version
FROM decisions WHERE zone_id <> 'e2e-test'
ORDER BY zone_id, decided_at DESC;
```

`age` under 1 h (the service decides every hour) and a `reason` that starts with the rule, e.g.
`no need: …` or `refill: …`.

Also have at hand: the Pi's power supply and a spare Ethernet cable or a phone hotspot the Pi
already knows, and a glass of water / a dry and a wet pot for the soil sensor.

**Emptying the DLQ** (only after looking at the messages: they are evidence of a problem):

```sh
DLQ=$(aws ssm get-parameter --name /smart-gardening/ingest/dlq_url --query Parameter.Value --output text)
aws sqs receive-message --queue-url "$DLQ" --max-number-of-messages 10 \
  --message-attribute-names All --visibility-timeout 30 \
  --query 'Messages[].{error: MessageAttributes.error.StringValue, body: Body}'
aws sqs purge-queue --queue-url "$DLQ"     # deletes all of them; allowed once every 60 s
```

Messages that failed because of a database error can be replayed instead of purged: see
"Dead-letter queue" in [`infra/server/README.md`](../../infra/server/README.md#dead-letter-queue).

## Decision service: start order

The `decision` service asks the decision API every hour and sends the commands to the Pi on its
own. **Keep it stopped while the Pi is off or its probe is not calibrated:**

```sh
dc stop decision          # on the server
```

Why: without good probe readings the API answers `sensor fault`, and once the probe has looked
bad for 48 h it can answer `blind dose`, a dose estimated from the weather alone. The service then
publishes commands that nobody receives (Pi off) or that water the bed on a guess (uncalibrated
probe), and fills `decisions` with them. If there are no readings at all in the last 72 h, the
service does not call the API (log `no readings in the last 72 h`).

When the Pi sends readings and its probe is calibrated:

```sh
dc run --rm --no-deps decision --once --dry-run   # one cycle: logs the decision and the commands, stores and sends nothing
dc start decision                                  # then let it run every hour
dc logs -f --tail=20 decision
```

Check the dry run's `dry run: decision not stored` line (rule, `valve_s`, `water_l`) and its
`decision warning` lines. If it would water absurd amounts, do not start the service; see the warnings
table below.

> [!WARNING]
> `deploy.sh` runs `docker compose up -d`, which **starts `decision` again** even if it was
> stopped by hand. After every deploy, stop it again (`dc stop decision`) if the Pi is still off
> or uncalibrated. A reboot of the server does not restart it (`restart: unless-stopped`).

### Reading its logs

`dc logs -f --tail=50 decision` shows one JSON line per event
(`dc logs --no-log-prefix decision | grep -v '"level": "info"'` for warnings and errors only):

| `msg` | Meaning |
|---|---|
| `decision stored` | One decision: `irrigate`, `rule`, `valve_s`, `water_l`, `openings`, `reason`, `command_id` |
| `decision warning` | A warning of the API's answer (`code`, `message`): table below |
| `command published` | One opening of the schedule sent to `smart-gardening/<device>/commands` (`pi-01` or `pi-02`; `opening` n `of` m) |
| `irrigation finished` | The Pi reported `irrigation_finished` for it; the next opening follows |
| `schedule ended` | `outcome`: `completed`; `expired` (not started: `valid_until` had passed); `rejected`, `timeout` (no `irrigation_finished` in `duration_s` + 5 min: Pi offline?) or `publish_failed`, which cancel the rest; `stopped` (shutdown) |
| `zone skipped: …` | The zone is still watering (previous schedule or an opening without `irrigation_finished`) |
| `decision API refused the request; not irrigating` / `decision API failed, retrying next cycle` | 4xx (see `problem`) / 5xx or the API is down: `dc ps decision-api`, `dc logs --tail=50 decision-api` |

The API's warnings and rules most likely to show up during the demo:

| Warning / rule | What it means | What to do |
|---|---|---|
| `stale_reading` | The newest reading is over 2 h old: the Pi stopped sending | Check the Pi (check 1). The decision is `sensor fault` (no watering) until fresh readings arrive, or `blind dose` once the outage passes 48 h |
| `probe_fault` | The soil probe failed the quality checks (missing, stuck at one value, out of range, impossible jump); the message names the flags | Check the probe's wiring and calibration on the Pi (`./run.sh -m gardening_node.check_sensors -n 5`, see `node/README.md`). With no good reading in the last 2 h the decision is `sensor fault` (no watering) |
| `short_window` | Less than 72 h of readings (normal right after the Pi starts sending) | Nothing: it goes away after 3 days. Stuck-probe detection is weaker meanwhile |
| `blind dose` (rule) | The probe has been down for over 48 h and the water balance says the bed is dry: a conservative dose without probe | Unexpected during the demo: stop `decision` and fix the Pi/probe first (see above) |
| `forecast_unavailable` | Open-Meteo did not answer: the decision used the current reading only | Nothing for the demo. If it persists: outbound HTTPS of the server (see `ML/src/service/README.md`, Troubleshooting) |
| `air_temp_unavailable` | No air temperature in the last 3 h, so the frost guard could not act | Check the DHT11 on the Pi (`air_temp` is null in `readings`); not blocking |

`no_valve_openings` (no opening in the last 72 h) is normal until the first irrigation.

## During the demo

Open before starting (one terminal each):

1. PostgreSQL tunnel (15432).
2. Grafana tunnel (3000), browser on the dashboard, logged in.
3. SSM shell on the server with `dc logs -f --tail=20 ingest` (shows `stored` for each reading).
4. SSM shell on the server with `dc logs -f --tail=20 decision` (decisions and commands).
5. Free terminal in the repo with the virtualenv active and `AWS_PROFILE` / `AWS_REGION` exported.

Order:

1. **Architecture** (1 min): Pi → MQTT/TLS with a device certificate → IoT Core → rule → SQS
   (+ DLQ) → ingestion → PostgreSQL → Grafana; decision service → IoT Core → Pi. No open ports
   on the server; access only through SSM.
2. **The Pis and their sensors**: show the hardware of both nodes (`pi-01` in `bed-1`, `pi-02` in
   `bed-2`) and the node logs (`journalctl -u smart-gardening-node -f`).
3. **Live data in Grafana**: soil moisture, temperature, humidity and light. Water the pot or
   cover the light sensor and wait for the next reading (logs of terminal 3, then Grafana).
4. **The full cycle: reading → decision → command → LED → events.**
   1. *Reading*: the latest point in Grafana (or step b of `e2e_check.py --skip-publish`).
   2. *Decision*: the **Irrigation decisions** panel in Grafana, or the `decisions` query of
      [Before the demo](#before-the-demo): time, `irrigate`, `water_l` and the `reason`, which starts
      with the rule of the behavior tree (`refill`, `rain expected`, `no need`…). Explain why. To
      show a decision live instead of waiting for the hourly one:
      `dc run --rm --no-deps decision --once --dry-run` in another server shell (it stores and
      sends nothing, and prints the decision and every command it would send).
   3. *Command*: when a decision waters, terminal 4 shows `command published` with its
      `command_id`, one per opening of the schedule.
   4. *LED*: the LED on the Pi (the simulated valve) turns on for the opening's `duration_s` and
      off by itself (the Pi's own timer).
   5. *Events*: terminal 4 shows `irrigation finished`; the **Irrigation events** panel and
      `irrigation_events` show `irrigation_started` and `irrigation_finished` with the same
      `command_id` as the decision (query in [Grafana does not open](#grafana-does-not-open)).
5. **Irrigation on demand**: if no decision waters during the demo (the usual case: the bed is not
   dry, or rain is coming), send a manual command; see
   [Decision service does not irrigate](#decision-service-does-not-irrigate):

   ```sh
   python tools/e2e_check/e2e_check.py --command --device pi-01 --zone bed-1
   python tools/e2e_check/e2e_check.py --command --device pi-02 --zone bed-2   # the second bed
   ```

   The LED of that Pi turns on for 10 s; step d prints `irrigation_started` and `irrigation_finished`, which
   also appear in `irrigation_events` / Grafana.
6. **Robustness**: send a message that breaks the contract and show that it ends up in the DLQ
   with its reason, not in the database:

   ```sh
   python tools/simulator/simulate.py --invalid      # terminal 3 logs "invalid message"
   python tools/e2e_check/e2e_check.py --skip-publish   # step e: WARN, DLQ 1
   ```

   Purge the DLQ afterwards (see above).
7. **End-to-end check**: run `e2e_check.py` and show `RESULT: OK`.

## Plan B

| Problem | Symptom | What to do |
|---|---|---|
| [Pi offline](#pi-offline) | Step b FAIL, no new points in Grafana | Simulator |
| [Messages in the DLQ](#messages-in-the-dlq) | Step e WARN | Look, then purge or replay |
| [Ingestion down](#ingestion-down) | Step c FAIL, ingest queue growing | Logs, restart |
| [Grafana does not open](#grafana-does-not-open) | Browser error on `localhost:3000` | Restart it; show the data with `psql` |
| [Decision service does not irrigate](#decision-service-does-not-irrigate) | No new decision or command | Manual command with `--command` |

### Pi offline

1. Quick fixes (2 min max): power, network (switch to the hotspot), `sudo systemctl restart smart-gardening-node`,
   `journalctl -u smart-gardening-node -n 50` (a certificate or endpoint error means a config problem,
   not something to fix live).
2. Otherwise, **use the simulator** as the node that is down (step b names it). It publishes contract-valid readings through
   IoT Core with your AWS credentials, so the rest of the chain is exactly the same. Say that the
   data is simulated.

   ```sh
   python tools/simulator/simulate.py --device pi-01 --zone bed-1 --count 0 --interval 30   # Ctrl+C to stop
   python tools/simulator/simulate.py --device pi-02 --zone bed-2 --count 0 --interval 30   # if pi-02 is down
   ```

   Stop it if the Pi comes back. It does not disconnect the Pi (it uses HTTPS, not an MQTT
   client ID), but both would write readings for the same device. While it runs, stop the decision
   service (`dc stop decision`): it would decide on simulated data and send commands that nobody
   receives. Start it again when the Pi is back ([start order](#decision-service-start-order)).
3. Commands cannot be shown without the Pi: show the command being published (step d prints its
   `command_id`) and explain the events the Pi would send.

### Messages in the DLQ

Look at them first (command in [Before the demo](#before-the-demo)), then by their `error`
attribute:

- `unknown_zone: ...`: a node with a wrong `ZONE` (e.g. `bed1`). Fix the node config; purge.
- Other contract errors: the producer sends something the contract does not allow. Fix the
  producer after the demo; purge.
- No `error` attribute: the database failed 5 times. Check `dc logs postgres ingest`, fix it,
  then replay (see `infra/server/README.md`).

During the demo a DLQ warning is not blocking: the data that matters is in the database.

### Ingestion down

On the server:

```sh
dc ps -a                              # ingest unhealthy / restarting / exited?
dc logs --tail=100 ingest postgres    # "database unavailable", credentials, permissions...
dc restart ingest
```

If it does not recover, redeploy (`sudo /opt/smart-gardening/repo/infra/server/scripts/deploy.sh main`).
Nothing is lost: messages wait in the queue (4 days) and are stored
when ingestion is back. Check with `e2e_check.py` step e (ingest queue going down to 0) and step c.

### Grafana does not open

1. Is the tunnel still running? Reopen it. Is port 3000 used by something else on the laptop?
   Use `"localPortNumber":["3001"]` and `http://localhost:3001`.
2. On the server: `dc ps grafana`, `dc logs --tail=50 grafana`, `dc restart grafana`.
3. Otherwise, **show the data straight from the database** (PostgreSQL tunnel):

   ```sh
   export PGPASSWORD=$(aws ssm get-parameter --name /smart-gardening/db/grafana_password \
     --with-decryption --query Parameter.Value --output text)     # read-only user
   psql "postgresql://grafana@localhost:15432/smart_gardening"
   ```

   ```sql
   -- Latest reading of each device
   SELECT DISTINCT ON (device_id) device_id, zone_id, ts, now() - ts AS age,
          soil_moisture_raw, soil_moisture, air_temp, air_humidity, light
   FROM readings ORDER BY device_id, ts DESC;

   -- Last hour of each node
   SELECT device_id, ts, soil_moisture_raw, air_temp, air_humidity, light
   FROM readings WHERE device_id IN ('pi-01', 'pi-02') AND ts > now() - interval '1 hour'
   ORDER BY device_id, ts;

   -- Latest decisions and the events of their commands
   SELECT d.decided_at, d.zone_id, d.irrigate, d.duration_s, d.reason, e.type, e.ts
   FROM decisions d LEFT JOIN irrigation_events e USING (command_id)
   ORDER BY d.decided_at DESC LIMIT 10;
   ```

### Decision service does not irrigate

1. On the server: `dc ps decision`, `dc logs --tail=50 decision` (or `e2e_check.py --skip-publish`
   steps f and g). It may simply have decided not to water (look at the latest `decisions` row and
   its `reason`): that is a valid result to show, and the warnings table in
   [Reading its logs](#reading-its-logs) says why. Was it stopped on purpose
   ([start order](#decision-service-start-order))? Then the manual command is the way.
2. **Send a manual command** with the end-to-end check (validated against the contract, 10 s,
   expires in 2 min):

   ```sh
   python tools/e2e_check/e2e_check.py --command --device pi-01 --zone bed-1
   python tools/e2e_check/e2e_check.py --command --device pi-02 --zone bed-2
   ```

   If step d fails with `rejected (reason: busy)`, the zone is already being watered (by an
   earlier manual command, or by a schedule of the decision service: `command published` in its
   log): wait for its `irrigation finished` and retry. `reason: expired` means the Pi's clock is wrong (check 2 of the list). Missing
   events: look for the command in `journalctl -u smart-gardening-node -n 50` on the Pi.

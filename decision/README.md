# Decision service

Closes the loop: once an hour it asks the [decision API](../ML/src/service/README.md) what to do
for each node, stores the answer in `decisions`, and turns the answer's schedule into irrigation
commands for the node.

- **Runs as:** the `decision` container of the server stack
  ([`infra/server/docker-compose.yml`](../infra/server/docker-compose.yml)), image built from
  [`Dockerfile`](Dockerfile) (non-root, read-only filesystem, 256 MB limit, about 50 MB used).
- **Reads:** `devices`, `readings`, `irrigation_events` (PostgreSQL, user `app`).
- **Writes:** `decisions`, one row per decision, "do not irrigate" included.
- **Calls:** `POST http://decision-api:8080/v1/decisions`.
- **Publishes:** commands on `smart-gardening/<device_id>/commands` (AWS IoT Core, QoS 1, the EC2
  instance role).
- **Contract:** [`docs/contracts`](../docs/contracts/README.md). Requests, answers and commands are
  validated against the schemas before they are used.

**When in doubt, do not irrigate.** Any error before the decision is stored (database, API,
contract) skips the node until the next cycle. A missed hour costs nothing.

## What one cycle does

For each device in `devices` with a zone other than `e2e-test`:

1. **Skip the zone if it is already watering:** an `irrigation_started` of the last
   900 s + 5 min without its `irrigation_finished`, or a schedule this service is still running.
   A `command_rejected` does not end an opening that started: for a started command it can only be
   a QoS 1 redelivery answered with `duplicate`, and the valve is still open.
2. **Build the request** (`decision_request.schema.json`): `decide_at` = now (UTC, whole seconds);
   the device's readings of the 72 h up to `decide_at`, newest 1000, one per `ts`
   (`soil_moisture_raw` always, `null` if the probe failed; the other sensors only when not NULL);
   the zone's valve openings of the same window from `irrigation_events` (`started_at` from
   `irrigation_started`, `duration_s` from the `irrigation_finished` of the same `command_id`, or
   the planned one while it is still open). No readings → the API is not called.
3. **Call the API** (30 s timeout). `4xx` → error log with the problem+json, no irrigation.
   `5xx`, timeout or connection error → error log, no irrigation, asked again next cycle.
4. **Store the decision** (after checking the answer against `decision_response.schema.json`):

   | Column | Value |
   |---|---|
   | `zone_id`, `decided_at` | from the answer |
   | `irrigate` | `irrigate` |
   | `duration_s` | `valve_s`, the valve time of the whole schedule (NULL when holding) |
   | `water_l` | `water_l` |
   | `reason` | `"<rule>: <reason>"`, e.g. `rain expected: … rain …` (Grafana's water-savings panel looks for "rain") |
   | `model_version` | `model.version` |
   | `command_id` | the first command's id (NULL when holding), so `irrigation_events` joins to it |

   If the row cannot be written, nothing is published.
5. **Run the schedule** in a thread for the zone. If `valid_until` has passed when the first
   opening is due, nothing is published (see below). For each opening: wait until `start_at`;
   publish the command (`duration_s` of the opening, `expires_at` = now + 10 min); then wait for
   its `irrigation_finished` (up to `duration_s` + 5 min) before the next one. A
   `command_rejected`, no answer in time, or a publish error cancels the rest of the schedule
   (warning in the log).

On `SIGTERM` (`docker compose stop`, a redeploy) the pending openings are cancelled and nothing
else is published. A command already on the node is not affected: the node's own timer closes the
valve.

### `valid_until` is the deadline to start

The API says not to act on a decision after `valid_until` (one hour after `decided_at`). This
service applies it to the **start** of the schedule only: if the first opening is due after
`valid_until` (the service was paused, or the opening itself is scheduled after it), nothing is
watered and the next cycle asks again. Once the first command is published, the whole schedule
runs, even past `valid_until`.

Why: the API splits a big dose into pulses separated by a 45-minute soak pause, so the later
pulses usually start after `valid_until` (in the API's own example, `decision_response-irrigate-pulses.json`,
the second pulse starts at 11:35 for a `valid_until` of 11:30). Stopping there would cut every
such dose to its first pulse. The next cycles would see that opening and answer
`recently irrigated`: the controller holds for `min_interval_h` (6 h, `ControllerSettings` in
`ML/src/control/controller.py`) after the newest opening started, so the zone would be left with
part of the dose for 6 hours, until the model decides again. In a local test, an `emergency` dose
of 18 openings (12 468 s) would have been cut to 3 (2 078 s).

The schedule keeps its other protections after `valid_until`: each opening waits for the
previous `irrigation_finished`, a rejection or a timeout cancels the rest, and `SIGTERM` stops it
without publishing more. While it runs, the zone is skipped by later cycles. This is still to be
confirmed with Diego (owner of the decision API); the API itself has not been changed.

The alternative, stopping at `valid_until` before every opening, is a small change in
[`schedule.py`](decision/schedule.py), but then the API should not return openings after
`valid_until`.

## Configuration

Environment variables (set in `docker-compose.yml`; the secrets come from
`/opt/smart-gardening/.env`, written by `infra/server/scripts/fetch-secrets.sh`):

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | (required) | PostgreSQL as `app` |
| `DECISION_API_URL` | `http://decision-api:8080` | Base URL of the decision API |
| `IOT_ENDPOINT` | (required, except `--dry-run`) | IoT Core data endpoint (SSM `/smart-gardening/iot/endpoint`) |
| `AWS_REGION` | (required, except `--dry-run`) | Region of the endpoint |
| `DECISION_INTERVAL_MIN` | `60` | Minutes between cycles. In compose, set it in the `.env` or the shell |
| `LOG_LEVEL` | `INFO` | In compose, `DECISION_LOG_LEVEL` |

Options: `--once` runs one cycle, waits for its schedules, and exits. `--dry-run` does everything
except writing `decisions` and publishing: the decision and every command it would send are
logged, without waiting for the schedule's times.

## On the server

```sh
cd /opt/smart-gardening/repo/infra/server
alias dc='sudo docker compose --env-file /opt/smart-gardening/.env'

dc ps decision                       # STATUS: Up … (healthy)
dc logs -f --tail=50 decision        # JSON lines
dc logs --no-log-prefix decision | jq -c 'select(.level != "info")'      # warnings and errors

# Try it without watering: one cycle, nothing stored or published
dc run --rm --no-deps decision --once --dry-run

# One real cycle now, instead of waiting for the next one. Stop the service first, or both
# could start a schedule for the same zone.
dc stop decision && dc run --rm --no-deps decision --once; dc start decision
```

`deploy.sh` builds and starts it with the rest of the stack. It starts after the migrations
(`db-roles`) and once `decision-api` is healthy.

Useful log messages:

| `msg` | Meaning |
|---|---|
| `decision stored` | One decision: `irrigate`, `rule`, `valve_s`, `water_l`, `openings`, `reason`, `command_id` |
| `command published` / `irrigation finished` | One opening of the schedule |
| `schedule ended` | `outcome`: `completed`, `expired` (not started: `valid_until` had passed), `rejected`, `timeout`, `publish_failed`, `stopped` |
| `zone skipped: …` | An irrigation or a schedule of the zone was still running |
| `decision API refused the request; not irrigating` | `4xx`: `problem` has the API's explanation. Fix the data or `ML/config` |
| `decision API failed, retrying next cycle; not irrigating` | `5xx`, timeout or the API is down |
| `no readings in the last 72 h, API not called` | The node has not sent anything for three days |

The container is `unhealthy` when the main loop has not touched its heartbeat for 3 minutes.

What it decided, in the database:

```sql
SELECT d.decided_at, d.zone_id, d.irrigate, d.duration_s, d.water_l, d.reason, e.type, e.ts
FROM decisions d LEFT JOIN irrigation_events e USING (command_id)
ORDER BY d.decided_at DESC LIMIT 20;
```

## Code

| Module | Role |
|---|---|
| [`service.py`](decision/service.py) | The loop and one decision per node (steps 1–4) |
| [`request.py`](decision/request.py) | Step 2: rows → request |
| [`api.py`](decision/api.py) | HTTP client (standard library) and its errors |
| [`schedule.py`](decision/schedule.py) | Step 5: one thread per zone |
| [`commands.py`](decision/commands.py) | Commands and the IoT publisher |
| [`store.py`](decision/store.py) | SQL |
| [`contract.py`](decision/contract.py) | Schemas of `docs/contracts` plus the rules they cannot express |
| [`health.py`](decision/health.py) | Docker health check |

## Tests

No network, database or AWS: the API, PostgreSQL and IoT Core are mocked, and time is faked.

```sh
pip install -r decision/requirements.txt          # in a virtualenv, Python 3.11
python -m unittest discover -s decision/tests -t decision
./dev.sh test decision                             # the same, with CI's pinned versions
```

To try it against a real database and the real API on a laptop, with the fake `.env` of
"Running it locally" in [`DB/README.md`](../DB/README.md#running-it-locally-no-aws):

```sh
cd infra/server
docker compose -p sg-local --env-file /tmp/sg.env up db-roles      # postgres + migrations
# insert some readings for pi-01 in bed-1 (psql, see DB/README.md), then
# (without --no-deps, compose also starts decision-api and waits until it is healthy):
docker compose -p sg-local --env-file /tmp/sg.env run --rm decision --once --dry-run
```

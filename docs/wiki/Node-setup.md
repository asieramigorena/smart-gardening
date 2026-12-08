# Node setup

How to turn a Raspberry Pi 5 with the [hardware](Hardware) into a working node. The full,
always-current instructions are in
[`node/README.md`](https://github.com/asieramigorena/smart-gardening/blob/main/node/README.md); this
page summarises them and explains how the node behaves.

## What runs on the Pi

One Python service, `smart-gardening-node`, run by **systemd** as the Pi's user. Its main loop
([`scheduler.py`](https://github.com/asieramigorena/smart-gardening/blob/main/node/src/gardening_node/scheduler.py)):

1. Takes a reading at start-up and then every `READ_INTERVAL_S` seconds (default 300, with a small
   random jitter).
2. Validates it against `docs/contracts/readings.schema.json` and publishes it to
   `smart-gardening/<THING_NAME>/readings` on AWS IoT Core (MQTT over TLS, port 8883, QoS 1,
   client ID = thing name, X.509 client certificate).
3. Listens on `smart-gardening/<THING_NAME>/commands` and executes `irrigate` commands: it opens
   the valve (LED), closes it on a timer thread after `duration_s`, and publishes
   `irrigation_started` / `irrigation_finished` or `command_rejected` (`invalid`, `duplicate`,
   `expired`, `busy`) on `.../events`.
4. If `METRICS_INTERVAL_S` is set, publishes the Pi's health on `.../metrics`, in the same process
   and MQTT connection (IoT Core allows one connection per thing).

The systemd unit is written by `setup.sh`: it starts after the network and time sync, restarts on
failure after 10 s, and does **not** restart on exit code 78 (configuration or certificate error),
so a broken config does not loop. Logs go to the journal:
`journalctl -u smart-gardening-node -f`.

## Before you start

- The device must exist in AWS: its name in `var.devices` in
  [`infra/main/variables.tf`](https://github.com/asieramigorena/smart-gardening/blob/main/infra/main/variables.tf),
  Terraform applied (creates the IoT thing, certificate and SSM parameters).
- Its zone must exist in PostgreSQL (a dbmate migration): readings for an unknown zone go to the
  dead-letter queue.
- The whole procedure for a new node (migration, Terraform, provisioning, decision API config) is in
  [Adding a node](https://github.com/asieramigorena/smart-gardening/blob/main/infra/README.md#adding-a-node).

## Steps

```bash
# 1. On the Pi (as the normal user, not root): system packages, I2C, virtualenv
git clone https://github.com/asieramigorena/smart-gardening.git
cd smart-gardening/node
./setup.sh            # if it enables I2C it asks for a reboot; run it again afterwards

# 2. On your laptop (AWS profile smart-gardening): certificate, key, endpoint and config to the Pi
node/provision.sh <ssh-host> <device-id> <zone>      # e.g. pi-01 bed-1

# 3. On the Pi again: installs and starts the systemd service
cd ~/smart-gardening/node && ./setup.sh
journalctl -u smart-gardening-node -f
```

`provision.sh` reads the device certificate and private key from SSM Parameter Store and the Amazon
root CA from Amazon Trust, and writes `/etc/smart-gardening/node.env` and
`/etc/smart-gardening/certs/` on the Pi, readable only by the Pi user. The private key never touches
the repository or the server.

## Configuration

`/etc/smart-gardening/node.env` (template:
[`node.env.example`](https://github.com/asieramigorena/smart-gardening/blob/main/node/node.env.example)):

| Variable | Default | Meaning |
|---|---|---|
| `IOT_ENDPOINT` | required | IoT Core data endpoint |
| `THING_NAME` | required | Device id, MQTT client ID and topic segment (e.g. `pi-01`) |
| `ZONE` | required | The bed (e.g. `bed-1`) |
| `READ_INTERVAL_S` | `300` | Seconds between readings (minimum 10) |
| `METRICS_INTERVAL_S` | `0` (off) | Seconds between health metrics (minimum 10) |
| `GROVE_ADC_ADDRESS` | `0x08` | `0x04` for older hats |
| `SOIL_RAW_DRY`, `SOIL_RAW_WET`, `SOIL_THETA_DRY`, `SOIL_THETA_WET` | `0`, `4095`, `0.0`, `1.0` | Probe calibration, see [Hardware](Hardware#soil-probe-calibration) |
| `SOIL_BED_LENGTH_M`, `SOIL_BED_WIDTH_M`, `SOIL_BED_DEPTH_M` | `2.4`, `1.0`, `0.4` | Bed size, for `soil_moisture` in m³ |

### Enabling node health metrics

Metrics are **off by default**. The IoT policy must allow the `metrics` topic first: IoT Core
disconnects a device that publishes on a topic its policy does not allow, which would also stop its
readings. So the order is: apply `infra/main`, deploy the server (migration and ingestion), then
set `METRICS_INTERVAL_S` (e.g. `60`) on the Pi and restart the service.

## Behaviour when things go wrong

| Situation | What the node does |
|---|---|
| A sensor fails | Sends `null` for its fields, never a made-up value; the other sensors still report |
| Network or IoT Core down | paho-mqtt keeps up to 168 QoS 1 messages in memory and sends them on reconnect (lost if the service restarts while offline); metrics are dropped, not queued, so they never push readings out |
| Clock not synchronised | Refuses to publish if the UTC year is before 2026, so readings never get wrong timestamps |
| Valve open when the connection drops | The local timer still closes it |
| Service stopped while irrigating | Closes the valve and sends `irrigation_finished` |
| Command repeated (QoS 1 redelivery) | `command_rejected` with `duplicate`, no second irrigation |
| Command while already irrigating | `command_rejected` with `busy`, not queued |

## Modes for testing

```bash
./run.sh -m gardening_node.scheduler --once      # one reading, published
./run.sh -m gardening_node.scheduler --dry-run   # read and validate, no network (works before provisioning)
./run.sh -m gardening_node.check_sensors -n 5 --led
```

Unit tests run without hardware (the `grove` and `lgpio` imports are lazy):
`PYTHONPATH=node/src python -m unittest discover -s node/tests -t node`.

## Updating a node

```bash
cd ~/smart-gardening && git pull && cd node && ./setup.sh
```

`setup.sh` updates the dependencies and the unit file if needed and restarts the service.

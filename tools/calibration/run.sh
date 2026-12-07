#!/bin/bash
# Calibration check, end to end (tools/calibration/README.md):
#   1. a fresh local stack (stack/docker-compose.yml: broker, topic rule, queue, ingest, DB, decision API)
#   2. this checkout's node code copied to a SEPARATE folder on the node (the running service and
#      its clone are not touched), run with the service's virtualenv
#   3. the node publishes the synthetic plan through `ssh -R` to the laptop's broker
#   4. its manifest is copied back to runs/; the checker compares it with the DB and the API, and
#      writes runs/<run>.png (chart) and runs/<run>.csv (one row per decision)
#
#   tools/calibration/run.sh <user@node-host> [--plan scenario|staircase] [--levels N] [--match-ml]
#                            [--device ID --zone ZONE] [--reuse] [--keep]
#
# --device/--zone send as another node (default: THING_NAME and ZONE of the node's node.env); the
# device must be in the database (DB/migrations) and in ML_SITE_CONFIG's devices.toml.
# --reuse keeps the running stack and its data instead of starting a fresh one (implies --keep).
# ML_SITE_CONFIG=<folder> runs the decision API on another garden.toml/devices.toml folder.
# --match-ml runs the node, for this run only, with the ML's calibration of its device
# (devices.toml) as SOIL_RAW_DRY/WET and SOIL_THETA_DRY/WET: what a calibrated pair looks
# like. Without it the node uses its own node.env.
# scenario (default): 120 h through every condition, the ML asked every hour of the last 72 h.
# staircase: --levels hours sweeping the raw count across the ADC range.
# --keep leaves the stack running afterwards (psql on localhost:25432, API on localhost:18080).
#
# Written by Diego Revilla on 07-12-2026
# Copyright University of Deusto
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HERE="$REPO/tools/calibration"
STACK=(docker compose -f "$HERE/stack/docker-compose.yml")
PY="$REPO/.venv/bin/python"
REMOTE_DIR="smart-gardening-calibration"               # beside ~/smart-gardening, never inside it
REMOTE_PY="\$HOME/smart-gardening/node/.venv/bin/python" # the service's environment, unchanged
REMOTE_MANIFEST="/tmp/synthetic-manifest.json"
BROKER_PORT=11883                                       # same port on the laptop and on the node
MAX_SKEW_S=60

usage() { sed -n 2,26p "$0" | sed 's/^# \{0,1\}//'; exit 2; }
[ $# -ge 1 ] || usage
HOST="$1"; shift
LEVELS=24; KEEP=0; PLAN=scenario; MATCH=0; DEVICE=""; ZONE=""; REUSE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --plan)   PLAN="$2"; shift 2 ;;
    --levels) LEVELS="$2"; shift 2 ;;
    --keep)   KEEP=1; shift ;;
    --match-ml) MATCH=1; shift ;;
    --device) DEVICE="$2"; shift 2 ;;
    --zone)   ZONE="$2"; shift 2 ;;
    --reuse)  REUSE=1; KEEP=1; shift ;;
    *) usage ;;
  esac
done
[ -x "$PY" ] || { echo "no .venv: run ./dev.sh setup" >&2; exit 1; }

# One SSH connection for every step: the password (if any) is asked once
CONTROL="$(mktemp -d)"
SSH=(ssh -o ControlMaster=auto -o ControlPath="$CONTROL/cm" -o ControlPersist=10m)
cleanup() {
  ssh -o ControlPath="$CONTROL/cm" -O exit "$HOST" 2>/dev/null || true
  rm -rf "$CONTROL"
  [ "$KEEP" = 1 ] || "${STACK[@]}" down -v --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

if [ "$REUSE" = 1 ]; then
  echo "== 1. Reusing the running stack"
  "${STACK[@]}" ps --status running decision-api | grep -q decision-api || { echo "the stack is not running" >&2; exit 1; }
else
  echo "== 1. Fresh local stack"
  "${STACK[@]}" down -v --remove-orphans >/dev/null 2>&1 || true
  "${STACK[@]}" up -d --build --wait
fi

echo "== 2. Node clock and code ($HOST:~/$REMOTE_DIR)"
# The node stamps its readings with its own clock: a skew moves them out of the decision window
SKEW=$(( $("${SSH[@]}" "$HOST" "date +%s") - $(date +%s) ))
if [ "${SKEW#-}" -gt "$MAX_SKEW_S" ]; then
  echo "  ! node clock is ${SKEW} s off the laptop's: its real readings are stamped wrong (check timedatectl)"
else
  echo "  node clock within ${MAX_SKEW_S} s of the laptop's"
fi
COPYFILE_DISABLE=1 tar -C "$REPO" --no-xattrs -czf - --exclude __pycache__ node/src/gardening_node docs/contracts \
  | "${SSH[@]}" "$HOST" "rm -rf ~/$REMOTE_DIR && mkdir -p ~/$REMOTE_DIR && tar -xzmf - -C ~/$REMOTE_DIR"

echo "== 3. Synthetic $PLAN through the tunnel"
# The series ends at the laptop's clock, not the node's: the API's weather window follows real time
ARGS=(--plan "$PLAN" --levels "$LEVELS" --now "$(date -u +%Y-%m-%dT%H:%M:%SZ)")
# the device to send as, and the ML's calibration of it (devices.toml of the site configuration)
[ -n "$DEVICE" ] || DEVICE=$("${SSH[@]}" "$HOST" "sed -n 's/^THING_NAME=//p' /etc/smart-gardening/node.env")
if [ -n "$DEVICE" ] && [ -n "$ZONE" ]; then ARGS+=(--device "$DEVICE" --zone "$ZONE"); fi
SITE_CONFIG="${ML_SITE_CONFIG:-$REPO}"
CAL=$("$PY" - "$DEVICE" "$SITE_CONFIG/devices.toml" <<'PYEOF'
import sys, tomllib
d = tomllib.load(open(sys.argv[2], "rb"))["devices"][sys.argv[1]]
print(",".join(str(d[k]) for k in ("raw_dry", "raw_wet", "theta_dry", "theta_wet")))
PYEOF
)
echo "  device $DEVICE, ML calibration raw_dry,raw_wet,theta_dry,theta_wet = $CAL"
# the scenario is written in θ and encoded with that calibration
if [ "$PLAN" = scenario ]; then ARGS+=(--ml-calibration "$CAL"); fi
NODE_ENV=""
if [ "$MATCH" = 1 ]; then
  IFS=, read -r RAW_DRY RAW_WET THETA_DRY THETA_WET <<< "$CAL"
  NODE_ENV="SOIL_RAW_DRY=${RAW_DRY%.*} SOIL_RAW_WET=${RAW_WET%.*} SOIL_THETA_DRY=$THETA_DRY SOIL_THETA_WET=$THETA_WET"
  echo "  node runs with the ML's calibration: $NODE_ENV"
fi
"${SSH[@]}" -o ExitOnForwardFailure=yes -R "127.0.0.1:$BROKER_PORT:127.0.0.1:$BROKER_PORT" "$HOST" \
  "cd ~/$REMOTE_DIR && $NODE_ENV PYTHONPATH=node/src $REMOTE_PY -m gardening_node.synthetic \
     --broker 127.0.0.1:$BROKER_PORT --manifest $REMOTE_MANIFEST ${ARGS[*]}"

echo "== 4. Manifest and check"
mkdir -p "$HERE/runs"
SUFFIX=""
if [ "$MATCH" = 1 ]; then SUFFIX="-matched"; fi
MANIFEST="$HERE/runs/$(date -u +%Y%m%dT%H%M%SZ)-$DEVICE-$PLAN$SUFFIX.json"
"${SSH[@]}" "$HOST" "cat $REMOTE_MANIFEST" > "$MANIFEST"
echo "manifest: $MANIFEST"
"$PY" "$HERE/check_calibration.py" "$MANIFEST"

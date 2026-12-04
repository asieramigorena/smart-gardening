#!/bin/bash
# Launches everything in ML/ with the project's virtualenv (.venv at the repository
# root), from wherever it is called. Run without arguments for the list of commands.
#
#   ML/run.sh setup                 create .venv and install the requirements
#   ML/run.sh pipeline              dataset → training set → dashboard data → notebooks
#   ML/run.sh dashboard             serve the dashboard on http://localhost:8765
#   ML/run.sh test                  the ML unit tests
#
# Written by Diego Revilla on 29-11-2026
# Copyright University of Deusto
set -euo pipefail

ML="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(dirname "$ML")"
PY="$REPO/.venv/bin/python"
cd "$REPO"

usage() {
  cat <<'EOF'
Usage: ML/run.sh <command> [arguments passed through]

Setup
  setup                     create .venv and install ML/requirements.txt (includes the notebook packages)

Data and training set
  dataset [args]            Darrington hourly table: USCRN probes + Open-Meteo (build_dataset.py)
  training-set [args]       features, targets and splits for the forest (build_training_set.py)
                            e.g. training-set --list, training-set --zone darrington

Dashboard
  weather [site|all]        Bilbao's observed weather, soil moisture and forecasts as issued (default all),
                            downloaded once: delete a file in data/raw/open_meteo to fetch it again
  dashboard-data            data/dashboard/app/: the two site series the dashboard shows
  dashboard [args]          serve it (--port 9000, --no-open)

Decision API (ML/src/service; contract docs/contracts/decision_api.openapi.yaml)
  api                       serve it on http://localhost:8080 (API_PORT=9000 ML/run.sh api to change)
  api-image                 build the container image smart-gardening/decision-api:local

Research notebooks (ML/notebooks, run in place so the saved outputs are fresh)
  baselines                 persistence / bucket / linear quantile scores
  replay                    season replay: behavior tree against the threshold baseline,
                            writes the JSON the season animation reads
  notebooks                 run both
  jupyter                   open JupyterLab on ML/notebooks

Checks
  test [-k pattern]         ML unit tests (e.g. test -k Control)
  lint                      ruff exactly as CI runs it

All at once
  pipeline                  dataset, training-set, weather, dashboard-data, notebooks, test
EOF
}

need_env() {
  [ -x "$PY" ] || { echo "No virtualenv at .venv: run  ML/run.sh setup" >&2; exit 1; }
}

need_module() {   # need_module <import name>
  "$PY" -c "import $1" 2>/dev/null || { echo "Missing $1: run  ML/run.sh setup" >&2; exit 1; }
}

run_notebook() {  # executes a notebook in place, stopping at the first failing cell
  need_module nbclient
  need_module sklearn
  need_module matplotlib
  echo "== running ML/notebooks/$1.ipynb"
  (cd "$ML/notebooks" && "$PY" - "$1.ipynb" <<'EOF'
import sys
import nbclient
import nbformat

path = sys.argv[1]
nb = nbformat.read(path, as_version=4)
nbclient.NotebookClient(nb, timeout=1800, kernel_name="python3", resources={"metadata": {"path": "."}}).execute()
nbformat.write(nb, path)
print(f"   {path}: done, outputs saved")
EOF
  )
}

cmd="${1:-help}"
[ $# -gt 0 ] && shift

case "$cmd" in
  setup)
    if [ ! -x "$PY" ]; then
      if command -v uv >/dev/null; then uv venv "$REPO/.venv"; else python3 -m venv "$REPO/.venv"; fi
    fi
    req="$ML/requirements.txt"
    if command -v uv >/dev/null; then uv pip install --python "$PY" -r "$req"
    else "$PY" -m pip install -r "$req"; fi
    ;;
  dataset)        need_env; exec "$PY" -u "$ML/src/build_dataset.py" "$@" ;;
  training-set)   need_env; exec "$PY" -u "$ML/src/build_training_set.py" "$@" ;;
  weather)
    need_env
    site="${1:-all}"
    [ $# -gt 0 ] && shift
    # coordinates come from ML/dashboard/metadata/site_weather.json
    case "$site" in
      all) "$PY" -u "$ML/dashboard/fetch_site_weather.py" bilbao "$@" ;;
      *)   "$PY" -u "$ML/dashboard/fetch_site_weather.py" "$site" "$@" ;;
    esac
    ;;
  dashboard-data) need_env; exec "$PY" -u "$ML/dashboard/build_dashboard_data.py" "$@" ;;
  dashboard)      need_env; exec "$PY" -u "$ML/dashboard/serve.py" "$@" ;;
  api)            need_env; PYTHONPATH="$ML/src" exec "$PY" -u -m service "$@" ;;
  api-image)      exec docker build -f "$ML/Dockerfile" -t smart-gardening/decision-api:local "$REPO" ;;
  baselines)      need_env; run_notebook baselines ;;
  replay)         need_env; run_notebook season_replay ;;
  notebooks)      need_env; run_notebook baselines; run_notebook season_replay ;;
  jupyter)
    need_env
    [ -x "$REPO/.venv/bin/jupyter-lab" ] || { echo "JupyterLab missing: run  ML/run.sh setup" >&2; exit 1; }
    exec "$REPO/.venv/bin/jupyter-lab" "$ML/notebooks" "$@"
    ;;
  test)           need_env; exec "$PY" -m unittest discover -s "$ML/tests" "$@" ;;
  lint)
    # shellcheck disable=SC2054  # the commas are ruff's --select list
    args=(check node ML DB tools docs/contracts --select E4,E7,E9,F)
    if command -v uvx >/dev/null; then exec uvx ruff@0.17.5 "${args[@]}"
    elif command -v ruff >/dev/null; then exec ruff "${args[@]}"
    else echo "ruff not found: install uv, or  pip install ruff==0.17.5" >&2; exit 1; fi
    ;;
  pipeline)
    need_env
    "$ML/run.sh" dataset
    "$ML/run.sh" training-set
    "$ML/run.sh" weather
    "$ML/run.sh" dashboard-data
    "$ML/run.sh" notebooks
    "$ML/run.sh" test
    ;;
  help|-h|--help) usage ;;
  *) echo "unknown command '$cmd'" >&2; echo >&2; usage >&2; exit 2 ;;
esac

#!/bin/bash
# Developer launcher for the whole repository: environment setup, the CI checks run locally
# with CI's exact versions, the local services, and the ML commands (ML/run.sh).
# Run without arguments for the list of commands.
#
#   ./dev.sh setup          one-time: .venv, node/.venv, .env, git hooks
#   ./dev.sh ci             everything CI checks, locally
#   ./dev.sh services up    PostgreSQL + migrations + sample data + Grafana in Docker
#   ./dev.sh ml dashboard   any ML/run.sh command
#
# Written by Diego Revilla on 29-11-2026
# Copyright University of Deusto
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$REPO"

PY="$REPO/.venv/bin/python"
CI_PYTHON=3.11                    # .github/workflows/python.yml (Raspberry Pi OS Bookworm)
RUFF=ruff@0.17.5                  # same pin as CI
COMPOSE=(docker compose -f "$REPO/infra/server/docker-compose.dev.yml")
DEV_DB_APP="postgresql://app:dev-app-password@localhost:15432/smart_gardening"

bold() { printf '\033[1m%s\033[0m\n' "$*"; }
ok()   { printf '  \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '  \033[33m!\033[0m %s\n' "$*"; }
fail() { printf '\033[31merror:\033[0m %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }
need_uv() { have uv || fail "uv is required (https://docs.astral.sh/uv/): curl -LsSf https://astral.sh/uv/install.sh | sh"; }

usage() {
  cat <<'EOF'
Usage: ./dev.sh <command> [arguments]

Environment
  setup                 .venv (Python 3.12, requirements-dev.txt), node/.venv (3.11, as on the Pi),
                        .env from .env.example, pre-commit hooks
  doctor                tool versions and what is missing

Checks (same commands and pinned versions as .github/workflows)
  lint                  ruff, CI's rule set
  test [suite...]       unit tests; suites: ml node contracts ingest decision simulator e2e calibration (default: all)
  test ingest-db        the ingestion store against the local dev database (needs services up)
  terraform             fmt -check, validate and tflint on infra/ (needs terraform, tflint)
  secrets               gitleaks over the working tree (needs gitleaks)
  ci                    lint + all tests + terraform + secrets (skips tools that are missing)

Local services (infra/server/docker-compose.dev.yml)
  services up           PostgreSQL :15432, migrations, sample data, Grafana :3000 (admin/admin)
  services down         stop (keeps the data)     services reset   stop and delete the data
  services ps|logs      status / follow the logs  services psql    psql shell as postgres

ML (forwards to ML/run.sh; ./dev.sh ml for its commands)
  ml <command> [args]   e.g. ml dashboard, ml pipeline, ml replay
EOF
}

# ------------------------------------------------------------------------------- tests
run_suite() {
  case "$1" in
    ml)
      [ -x "$PY" ] || fail "no .venv: run ./dev.sh setup"
      bold "== ML (ML/tests)"
      "$PY" -m unittest discover -s ML/tests ;;
    node)
      [ -x node/.venv/bin/python ] || fail "no node/.venv: run ./dev.sh setup"
      bold "== node (node/tests)"
      PYTHONPATH=node/src node/.venv/bin/python -m unittest discover -s node/tests -t node ;;
    contracts)
      need_uv; bold "== contracts (docs/contracts)"
      uv run -q --no-project --python "$CI_PYTHON" --with-requirements docs/contracts/requirements.txt \
        python -m unittest discover -s docs/contracts -p "test_*.py" ;;
    decision)
      need_uv; bold "== decision (decision/tests)"
      uv run -q --no-project --python "$CI_PYTHON" --with-requirements decision/requirements.txt \
        python -m unittest discover -s decision/tests -t decision ;;
    ingest|simulator|e2e|calibration|ingest-db)
      need_uv
      local args
      case "$1" in
        ingest)    bold "== ingest (DB/ingest/tests)";  args=(-s DB/ingest/tests -t DB/ingest) ;;
        ingest-db) bold "== ingest against the dev database"
                   "${COMPOSE[@]}" ps --status running postgres 2>/dev/null | grep -q postgres \
                     || fail "the dev database is not running: ./dev.sh services up"
                   args=(-s DB/ingest/tests -t DB/ingest -p "test_store_integration.py") ;;
        simulator) bold "== simulator (tools/simulator)"; args=(-s tools/simulator) ;;
        e2e)       bold "== e2e check (tools/e2e_check)"; args=(-s tools/e2e_check) ;;
        calibration) bold "== calibration check (tools/calibration)"; args=(-s tools/calibration) ;;
      esac
      INGEST_TEST_DATABASE_URL="$([ "$1" = ingest-db ] && echo "$DEV_DB_APP" || echo "${INGEST_TEST_DATABASE_URL:-}")" \
        uv run -q --no-project --python "$CI_PYTHON" \
          --with-requirements DB/ingest/requirements.txt --with-requirements tools/e2e_check/requirements.txt \
          python -m unittest discover "${args[@]}" ;;
    *) fail "unknown suite '$1' (ml node contracts ingest decision simulator e2e calibration ingest-db)" ;;
  esac
}

cmd_test() {
  local suites=("$@")
  [ ${#suites[@]} -eq 0 ] && suites=(ml node contracts ingest decision simulator e2e calibration)
  local failed=()
  for s in "${suites[@]}"; do
    run_suite "$s" || failed+=("$s")
  done
  echo
  if [ ${#failed[@]} -gt 0 ]; then fail "failed: ${failed[*]}"; fi
  ok "all suites passed: ${suites[*]}"
}

cmd_lint() {
  bold "== ruff (CI rule set)"
  if have uvx; then uvx -q "$RUFF" check node ML DB decision tools docs/contracts --select E4,E7,E9,F
  elif [ -x "$REPO/.venv/bin/ruff" ]; then "$REPO/.venv/bin/ruff" check node ML DB decision tools docs/contracts --select E4,E7,E9,F
  else fail "ruff not found: run ./dev.sh setup"; fi
}

cmd_terraform() {
  have terraform || { warn "terraform not installed (cd infra && mise install): skipped"; return 0; }
  bold "== terraform (infra/)"
  (cd infra && terraform fmt -check -recursive -diff)
  for module in bootstrap main; do
    terraform -chdir="infra/$module" init -backend=false -input=false >/dev/null
    terraform -chdir="infra/$module" validate
  done
  if have tflint; then
    (cd infra && tflint --init >/dev/null && for m in bootstrap main; do tflint --chdir="$m" --config="$PWD/.tflint.hcl"; done)
  else warn "tflint not installed: skipped"; fi
}

cmd_secrets() {
  have gitleaks || { warn "gitleaks not installed (brew install gitleaks): skipped"; return 0; }
  bold "== gitleaks (working tree)"
  gitleaks dir -v --redact .
}

# ------------------------------------------------------------------------------- setup
cmd_setup() {
  need_uv
  bold "== .venv (whole repository, Python 3.12)"
  [ -x "$PY" ] || uv venv --python 3.12 "$REPO/.venv"
  uv pip install -q --python "$PY" -r requirements-dev.txt
  ok "$("$PY" --version) with requirements-dev.txt"

  bold "== node/.venv (Python $CI_PYTHON, --no-deps as on the Pi)"
  [ -x node/.venv/bin/python ] || uv venv -q --python "$CI_PYTHON" node/.venv
  uv pip install -q --python node/.venv/bin/python --no-deps -r node/requirements.txt
  ok "node/.venv ready (unit tests only: the sensors need the Pi)"

  bold "== .env"
  if [ -f .env ]; then ok ".env exists"
  else cp .env.example .env; warn ".env created from .env.example"; fi

  bold "== git hooks"
  have pre-commit || uv tool install -q pre-commit   # isolated, on PATH (~/.local/bin), as pipx would
  pre-commit install >/dev/null && ok "pre-commit hooks installed (gitleaks, terraform fmt)"
  echo
  ok "done. Next: ./dev.sh doctor"
}

cmd_doctor() {
  bold "== tools"
  local t
  for t in uv docker terraform tflint mise gitleaks pre-commit aws code; do
    if have "$t"; then ok "$t  $("$t" --version 2>/dev/null | head -1)"; else warn "$t  missing"; fi
  done
  bold "== environments"
  if [ -x "$PY" ]; then ok ".venv  $("$PY" --version)"; else warn ".venv missing: ./dev.sh setup"; fi
  if [ -x node/.venv/bin/python ]; then ok "node/.venv  $(node/.venv/bin/python --version)"; else warn "node/.venv missing: ./dev.sh setup"; fi
  if [ -f .env ]; then ok ".env present"; else warn ".env missing: ./dev.sh setup"; fi
  bold "== data"
  local d
  for d in data/processed data/training data/dashboard/app data/simulation; do
    if [ -d "$d" ]; then ok "$d"; else warn "$d not built (./dev.sh ml pipeline)"; fi
  done
  bold "== services"
  if have docker && docker info >/dev/null 2>&1; then
    "${COMPOSE[@]}" ps --format '  {{.Service}}: {{.State}} {{.Status}}' 2>/dev/null | grep . || warn "dev stack not running"
  else warn "Docker is not running"; fi
}

cmd_services() {
  have docker || fail "Docker is required for the local services"
  case "${1:-up}" in
    up)
      "${COMPOSE[@]}" up -d --wait postgres grafana
      ok "PostgreSQL  localhost:15432  (postgres / dev-postgres-password; app / dev-app-password)"
      ok "Grafana     http://localhost:3000  (admin / admin)" ;;
    down)  "${COMPOSE[@]}" down ;;
    reset) "${COMPOSE[@]}" down -v ;;
    ps)    "${COMPOSE[@]}" ps -a ;;
    logs)  shift; "${COMPOSE[@]}" logs -f "$@" ;;
    psql)  "${COMPOSE[@]}" exec postgres psql -U postgres -d smart_gardening ;;
    *) fail "unknown services command '$1' (up down reset ps logs psql)" ;;
  esac
}

cmd="${1:-help}"
[ $# -gt 0 ] && shift
case "$cmd" in
  setup)     cmd_setup ;;
  doctor)    cmd_doctor ;;
  lint)      cmd_lint ;;
  test)      cmd_test "$@" ;;
  terraform) cmd_terraform ;;
  secrets)   cmd_secrets ;;
  ci)        cmd_lint; cmd_test; cmd_terraform; cmd_secrets; echo; ok "local CI passed" ;;
  services)  cmd_services "$@" ;;
  ml)        exec "$REPO/ML/run.sh" "$@" ;;
  help|-h|--help) usage ;;
  *) echo "unknown command '$cmd'" >&2; echo >&2; usage >&2; exit 2 ;;
esac

# Development environment

One-time setup, then everything runs from the scripts below in a terminal. Needs
[uv](https://docs.astral.sh/uv/) and, for the local services, Docker.

```sh
./dev.sh setup     # .venv, node/.venv, .env, pre-commit hooks
./dev.sh doctor    # what is installed, built and running
```

## Repository map

| Folder | Component | Runs on | Entry points |
|---|---|---|---|
| `node/` | sensor node (MQTT publisher) | Raspberry Pi | `node/run.sh -m gardening_node.scheduler` |
| `infra/` | Terraform (AWS) and the server's Docker Compose stack | AWS, EC2 | `infra/server/scripts/deploy.sh` |
| `DB/` | migrations and the SQS → PostgreSQL ingestion service | server | `python -m ingest` |
| `decision/` | decision service: asks the decision API every hour, stores `decisions`, publishes commands | server, container `decision` | `python -m decision [--once] [--dry-run]` |
| `docs/contracts/` | message schemas shared by the node, ingest and tools | — | `test_contracts.py` |
| `tools/` | reading simulator, end-to-end check, node → ML calibration check | laptop | `simulate.py`, `e2e_check.py`, `calibration/run.sh` |
| `ML/src/` | production ML: data, training set, behavior tree | server (planned) | `ML/run.sh` |
| `ML/src/service/` | decision API: the model over HTTP, port 8080 (`docs/contracts/decision_api.openapi.yaml`) | server, container `decision-api` | `ML/run.sh api`, `ML/run.sh api-image` |
| `ML/notebooks/` | research: baselines, season replay | laptop | `ML/run.sh baselines`, `replay` |
| `ML/dashboard/` | local dashboard | laptop | `ML/run.sh dashboard` |

## Environments

| Environment | Python | Contents | Used for |
|---|---|---|---|
| `.venv` | 3.12 | `requirements-dev.txt`: every component's libraries, Jupyter, ruff, debugpy | the editor, debugging, ML, notebooks |
| `node/.venv` | 3.11 | `node/requirements.txt` with `--no-deps`, as on the Pi | node tests |
| uv-managed, per suite | 3.11 | each component's pinned requirements | `./dev.sh test` (same versions as CI) |

`.venv` resolves every import in the editor once the editor knows each component's import root
(see [Editor](#editor)). The tests still run each component in its own CI-identical environment, so
"passes locally" means "passes in CI".

## Commands

```sh
./dev.sh ci                    # everything CI checks: lint, all test suites, terraform, gitleaks
./dev.sh lint                  # ruff with CI's rules (ruff.toml says the same for the editor)
./dev.sh test [ml node contracts ingest simulator e2e]
./dev.sh services up           # PostgreSQL :15432 + migrations + sample data + Grafana :3000
./dev.sh test ingest-db        # the ingestion store against that database
./dev.sh services psql | logs | down | reset
./dev.sh ml <command>          # = ML/run.sh <command>: dataset, training-set, dashboard, pipeline, …
```

Terraform, TFLint and gitleaks are optional locally: `ci` skips them with a notice when missing
(`cd infra && mise install`, `brew install gitleaks`).

## Editor

Editor configuration is personal and not committed (`.vscode/` is git-ignored). What the repository
does provide applies to any editor: `ruff.toml` holds CI's lint rules, so an editor running ruff
underlines exactly what CI would fail on, and `.editorconfig` keeps whitespace consistent.

If you use VS Code, point the Python interpreter at `.venv/bin/python` and add each component's
import root to `python.analysis.extraPaths`: `ML/src`, `ML/dashboard`, `node/src`, `DB/ingest`,
`decision`, `tools/simulator`, `tools/e2e_check`, `docs/contracts`. Suggestions that match CI: no
format-on-save for Python (CI checks no style, and reformatting would rewrite teammates' code),
but format Terraform on save because CI runs `terraform fmt -check` (see
[infra/README.md](../infra/README.md#editor-setup-vs-code)). Pylance's basic type checking reports
about 180 pandas and numpy stub false positives on this code base; turning it off and keeping
`reportPossiblyUnbound` and `reportRedeclaration` as warnings keeps the checks that catch real bugs.
Notebook outputs are committed, so run them with `ML/run.sh baselines` / `replay` before committing.

### Debugging the Pi

```sh
# on the Pi
node/.venv/bin/pip install debugpy
node/.venv/bin/python -m debugpy --listen 127.0.0.1:5678 --wait-for-client -m gardening_node.check_sensors
# on the laptop
ssh -N -L 5678:127.0.0.1:5678 <pi-host>
```

then attach your debugger to `127.0.0.1:5678`, mapping your local clone to the path of the clone
on the Pi (in VS Code: a `debugpy` attach configuration with `pathMappings`).

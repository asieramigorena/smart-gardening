# Development environment

One-time setup, then everything runs from VS Code (tasks and debug configurations) or from the
same scripts in a terminal. Needs [uv](https://docs.astral.sh/uv/) and, for the local services,
Docker.

```sh
./dev.sh setup     # .venv, node/.venv, .env, pre-commit hooks
./dev.sh doctor    # what is installed, built and running
code .             # accept the recommended extensions
```

## Repository map

| Folder | Component | Runs on | Entry points |
|---|---|---|---|
| `node/` | sensor node (MQTT publisher) | Raspberry Pi | `node/run.sh -m gardening_node.scheduler` |
| `infra/` | Terraform (AWS) and the server's Docker Compose stack | AWS, EC2 | `infra/server/scripts/deploy.sh` |
| `DB/` | migrations and the SQS → PostgreSQL ingestion service | server | `python -m ingest` |
| `docs/contracts/` | message schemas shared by the node, ingest and tools | — | `test_contracts.py` |
| `tools/` | reading simulator and end-to-end check | laptop | `simulate.py`, `e2e_check.py` |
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

`.venv` resolves every import in the editor (`python.analysis.extraPaths` lists each component's
import root). The tests still run each component in its own CI-identical environment, so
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

## VS Code

| Where | What |
|---|---|
| Testing panel | the ML suite (unittest) |
| Run Task (`Cmd+Shift+B` = local CI) | every `dev.sh` / `ML/run.sh` command: tests per suite, services, dashboard, pipeline, notebooks |
| Run and Debug (F5) | current file; current test file (any component); dashboard server (opens the browser when ready, breakpoints in `inference.py` and `control/` hit per request); training-set and dataset builds; node, ingest and ML suites; simulator dry run; e2e check; attach to a local `debugpy` process or to the Pi through an SSH tunnel |
| SQLTools | connection to the local dev database |
| Notebooks | kernel = `.venv`; outputs are committed, so run them with `ML/run.sh baselines` / `replay` before committing |

Editor rules: ruff underlines what CI would fail on; there is no format-on-save for Python (CI
checks no style, and reformatting would rewrite teammates' code), but Terraform is formatted on
save because CI runs `terraform fmt -check`. `.editorconfig` keeps whitespace consistent across
editors. Type checking is off: on this code base Pylance's basic mode reports about 180 pandas and
numpy stub false positives; the checks that catch real bugs (possibly unbound variables,
redeclarations) are on.

### Debugging the Pi

```sh
# on the Pi
node/.venv/bin/pip install debugpy
node/.venv/bin/python -m debugpy --listen 127.0.0.1:5678 --wait-for-client -m gardening_node.check_sensors
# on the laptop
ssh -N -L 5678:127.0.0.1:5678 <pi-host>
```

then F5 → "Attach: Raspberry Pi node (SSH tunnel)" and give the path of the clone on the Pi.

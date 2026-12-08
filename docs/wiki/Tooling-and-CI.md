# Tooling and CI

What each tool and workflow does and which problem it solves. The CI reference with every pinned
version is [`docs/ci.md`](https://github.com/asieramigorena/smart-gardening/blob/main/docs/ci.md);
the local environment is described in
[`docs/development.md`](https://github.com/asieramigorena/smart-gardening/blob/main/docs/development.md).

## Continuous integration (GitHub Actions)

CI runs on every pull request and every push to `main` (and to `dev`, the integration branch used
until 8 December 2026). It **only checks** the code: there is no deployment, no AWS access, and no
secret other than the automatic read-only `GITHUB_TOKEN`.

| Workflow | Job (check name) | Runs when these change | What runs | Problem it solves |
|---|---|---|---|---|
| [`security.yml`](https://github.com/asieramigorena/smart-gardening/blob/main/.github/workflows/security.yml) | `Security / gitleaks` | Always | gitleaks 8.30.0 on the new commits | A secret that skipped the pre-commit hook is caught before merge |
| [`python.yml`](https://github.com/asieramigorena/smart-gardening/blob/main/.github/workflows/python.yml) | `Python / lint` | `node/`, `ML/`, `DB/`, `decision/`, `tools/`, `docs/contracts/`, `garden.toml`, `devices.toml` | `ruff check --select E4,E7,E9,F` (ruff 0.17.5) | Syntax errors, undefined names and unused imports, without arguing about style |
| `python.yml` | `Python / contracts` | `docs/contracts/` | `test_contracts.py`: schemas are valid draft 2020-12, valid examples pass, invalid ones fail | A schema change cannot break the agreed messages unnoticed |
| `python.yml` | `Python / ingest` | `DB/`, `tools/`, `decision/`, `docs/contracts/` | Tests of the ingestion service, simulator, end-to-end check and calibration check (SQS, AWS and PostgreSQL mocked) | The data path stays correct |
| `python.yml` | `Python / decision` | `decision/`, `docs/contracts/` | Tests of the decision service (API, PostgreSQL, IoT mocked; time faked) | Requests, stored decisions, commands and schedules follow the contract |
| `python.yml` | `Python / node` | `node/`, `docs/contracts/` | Tests of the node: config, readings against the contract, sensor failures, DHT11 decoding, commands, metrics | Node logic is tested without a Pi |
| `python.yml` | `Python / ml` | `ML/`, `garden.toml`, `devices.toml`, `docs/contracts/` | Tests of the garden model, training set, controller, forecaster and API; also validate the root `garden.toml` and `devices.toml` | A bad zone, soil or device entry is caught before it reaches the server |
| [`infra.yml`](https://github.com/asieramigorena/smart-gardening/blob/main/.github/workflows/infra.yml) | `Infra / terraform` | `infra/` | `terraform fmt -check`, `init -backend=false`, `validate` and `tflint` in `infra/bootstrap` and `infra/main` | Terraform errors and bad practices are caught without touching AWS |

All Python jobs use Python 3.11, the version of Raspberry Pi OS Bookworm on the Pis.

### How the workflows are built, and why

- **Path filtering inside the workflow, not in `on:`.** A workflow skipped by `on.paths` never
  reports a status, so a required check would wait forever and block the merge. Each workflow always
  starts; a small `changes` job (`dorny/paths-filter`) decides which jobs run, and a skipped job
  counts as passed. If the filter itself fails, the jobs run anyway, so a broken filter cannot let a
  pull request merge unchecked.
- **Pinned action SHAs.** Every action is pinned to a full commit SHA with the version in a comment
  (`actions/checkout@3d3c42e… # v7.0.1`), because a tag can be moved to different code. **Pinned
  tool versions** (ruff, Python, jsonschema, the components' requirements, Terraform, TFLint, mise,
  gitleaks) mean a new upstream release cannot break CI without a code change.
- **Least privilege.** Workflows default to `permissions: contents: read`; only the jobs that list a
  pull request's files or commits also get `pull-requests: read`. Checkouts use
  `persist-credentials: false`. gitleaks does not comment on pull requests (that would need write
  access).
- **Concurrency.** A new push to a pull request cancels its previous run; runs on the main branches
  are never cancelled, so every commit there gets a result.

## Dependabot

[`.github/dependabot.yml`](https://github.com/asieramigorena/smart-gardening/blob/main/.github/dependabot.yml)
opens **one weekly pull request against `main`** that updates the pinned GitHub Actions (all actions
grouped, commit prefix `ci`). Pinning to SHAs makes builds reproducible but would leave actions
outdated forever; Dependabot keeps them current while every update is still reviewed like any other
pull request (for example #76, `ci: bump jdx/mise-action from 5.2.9 to 5.5.0`). Tool versions inside
the workflows are updated by hand.

## Local checks before pushing

| Tool | Config | What it does |
|---|---|---|
| **pre-commit** | [`.pre-commit-config.yaml`](https://github.com/asieramigorena/smart-gardening/blob/main/.pre-commit-config.yaml) | Runs **gitleaks** (secret scanning, same version as CI) and **terraform fmt** on every commit. A secret that reaches a pushed commit stays in the history and must be revoked, so it is blocked before the commit exists |
| **ruff** | [`ruff.toml`](https://github.com/asieramigorena/smart-gardening/blob/main/ruff.toml) | Same rule selection as CI, so an editor underlines exactly what CI would fail on; target Python 3.11 |
| **mise** | [`infra/mise.toml`](https://github.com/asieramigorena/smart-gardening/blob/main/infra/mise.toml) | Single source of truth for the **Terraform (1.17.2) and TFLint (0.66.0)** versions, used by developers (`mise install`) and by CI (`jdx/mise-action`); also sets `AWS_PROFILE=smart-gardening` inside `infra/`. Upgrading means changing this one file |
| **tflint** | [`infra/.tflint.hcl`](https://github.com/asieramigorena/smart-gardening/blob/main/infra/.tflint.hcl) | Terraform linter with the recommended rules and the AWS ruleset 0.50.0, shared by both root modules |
| **.editorconfig** | [`.editorconfig`](https://github.com/asieramigorena/smart-gardening/blob/main/.editorconfig) | Consistent whitespace in any editor |
| **.gitignore** | [`.gitignore`](https://github.com/asieramigorena/smart-gardening/blob/main/.gitignore) | Keeps `.env`, `*.pem`, `*.key`, Terraform state, `*.tfvars`, saved plans and `backend.hcl` out of git |

### `dev.sh`

[`dev.sh`](https://github.com/asieramigorena/smart-gardening/blob/main/dev.sh) is the one entry point
for local work. It runs each test suite in its own environment with CI's pinned versions (via
[uv](https://docs.astral.sh/uv/)), so "passes locally" means "passes in CI".

```sh
./dev.sh setup                 # .venv, node/.venv, .env, pre-commit hooks
./dev.sh doctor                # what is installed, built and running
./dev.sh ci                    # everything CI checks: lint, all tests, terraform, gitleaks
./dev.sh test [ml node contracts decision ingest simulator e2e calibration]
./dev.sh services up           # PostgreSQL :15432 + migrations + sample data + Grafana :3000
./dev.sh ml <command>          # ML/run.sh: dataset, dashboard, api, …
```

## Testing tools

### Simulator

[`tools/simulator/`](https://github.com/asieramigorena/smart-gardening/blob/main/tools/simulator/README.md)
publishes fake, contract-valid readings to IoT Core, over HTTPS with the developer's AWS credentials
or over MQTT with a device certificate (which also tests the device policy). `--invalid` sends
readings that break exactly one rule, to check that they end in the DLQ. **Problem it solves:**
testing the IoT rule → SQS → ingestion → PostgreSQL chain and Grafana without a Raspberry Pi, and a
plan B for the demo if a Pi is offline.

### End-to-end check

[`tools/e2e_check/`](https://github.com/asieramigorena/smart-gardening/blob/main/tools/e2e_check/README.md)
checks the deployed system from a laptop in about 10 seconds: server online, fresh readings from
every node, a test reading through the whole ingest path (in the test-only zone `e2e-test`), an
optional irrigation command and its events, the queues, the decision API and the latest decisions.
**Problem it solves:** one command answers "does everything work right now?" before a demo or after
a deploy, and names the node or step that fails. See [Operations](Operations#end-to-end-check).

### Calibration check

[`tools/calibration/`](https://github.com/asieramigorena/smart-gardening/blob/main/tools/calibration/README.md)
runs the server's reading path on a laptop (Mosquitto and a small script standing in for IoT Core
and its topic rule, ElasticMQ for SQS, the unchanged `ingest` and decision API images) and makes a
real Pi publish a scripted scenario through an SSH tunnel: 120 h of moist, drying, dry, watered,
hot, frost and probe-fault phases, or a staircase of known values. It then compares what the node
meant with what the model used, and the rule of each phase with the expected one. **Problem it
solves:** the node and the decision API convert raw probe counts with calibrations kept in two
files; this proves they agree end to end (`OK calibrated`) before a node's decisions are trusted.

## Git workflow

- **`main` is the integration branch.** Until 8 December 2026 pull requests went into `dev`; commit
  `957f2c2` ("chore: use main as the integration branch") moved Dependabot, the docs and
  `deploy.sh` to `main`. The server deploys `main`.
- **Short-lived branches** named by purpose: `feature/…`, `fix/…`, `chore/…`, `docs/…`, `ci/…`
  (e.g. `feature/node-system-metrics`, `fix/grafana-layout`).
- **Pull requests into `main`, reviewed by a teammate**, with all CI checks green before merging.
  Pull requests that change a contract carry the matching schema, examples and code together; the
  new-node checklist in
  [`infra/README.md`](https://github.com/asieramigorena/smart-gardening/blob/main/infra/README.md#checklist)
  is copied into the pull request of each new node.
- **Conventional commits**: `type(scope): summary`, e.g. `feat(node): publish CPU, memory and disk
  metrics when enabled`, `fix(grafana): …`, `docs(contracts): …`, `ci: …`. Most commits follow it
  (87 of 110 non-merge commits at the time of writing).
- **Never** `git commit --no-verify`: the hooks are the first line against leaked secrets.

# VeloCast

Hourly demand forecasting for BIXI Montréal bike stations, built the way a production ML service is built: versioned training, data quality checks, weekly retraining with Prefect, a model registry with an evaluation gate and an approval step, a containerized inference API that picks up new models without a restart, and (in later phases) event-driven scaling on EKS, monitoring and cost tracking.

The model itself is intentionally simple. The point of the project is everything around it: taking a data scientist's notebook and turning it into something a team can deploy, observe and pay for without surprises.

## Where it starts

`notebooks/01_poc_bixi_demand.ipynb` is the hand-off: a working but rough notebook. It one-hot encodes every station, splits train and test at random (so the model sees the future), saves a pickle called `model_final_v2.pkl` and asks the engineering team to "put this behind an API". Everything else in this repo is the answer to that request.

| PoC notebook | This repo |
|---|---|
| Random train/test split | Time-based holdout (last 4 weeks) |
| No reference point for the score | Compared against a station x weekday x hour baseline |
| One-hot stations (breaks on new stations) | Target-encoded stations, unknown ones still get a prediction |
| Squared error on counts | Poisson loss, suited to count data |
| Feature code lives in the notebook | Feature logic packaged inside the model pipeline, so training and serving can't drift apart |
| `pickle.dump` | MLflow tracking, registry, `@champion` alias, promotion gate |
| "Put this behind an API" | FastAPI service with validation, readiness checks and structured logs, in Docker |

## Architecture

```
BIXI trip CSVs ──┐
                 ├── velocast-ingest ──> hourly_station_demand.parquet
Open-Meteo ──────┘                               │
                                                 v
                                         velocast-validate
                                    (schema, nulls, ranges, volume)
                                                 │
                                                 v
                                          velocast-train
                                   (baseline, holdout, eval tags)
                                                 │
                     Prefect flow, weekly ───────┤
                                                 v
                                   MLflow registry: @challenger
                                                 │
                       GitHub Actions "promote-model" + approval
                                                 v
                                   @champion   (@previous kept for rollback)
                                                 │  polled every 30 s
                                                 v
                                     FastAPI service (Docker)
                                  /predict  /ready  /health  /model
```

## Quick start

```bash
pip install -e ".[train,serve,dev]"
make data      # synthetic sample in the real BIXI file layout, no download needed
make train     # logs to a local MLflow sqlite store and registers the model
make serve     # http://localhost:8000/docs
make test
```

With Docker:

```bash
make data
docker compose up -d --build              # mlflow, prefect, scheduler, api
docker compose run --rm trainer           # first model, becomes @champion
```

MLflow UI: http://localhost:5000. Prefect UI: http://localhost:4200. API docs: http://localhost:8000/docs.

Example request:

```bash
curl -X POST localhost:8000/predict -H 'content-type: application/json' -d '{
  "items": [{
    "station": "Station 001 (Plateau-Mont-Royal)",
    "hour": "2024-07-10T17:00:00",
    "temperature": 24, "precipitation": 0, "wind_speed": 10
  }]
}'
```

## Using the real BIXI data

1. Download a year of trip history from BIXI's open data page (also listed on the City of Montréal open data portal) and unzip the CSV files into `data/raw/bixi/`. Both the 2022+ layout (`STARTSTATIONNAME`, `STARTTIMEMS`) and the 2014 to 2021 layout are supported.
2. Run `make ingest`. Hourly weather for the same dates is pulled from the Open-Meteo archive API (free, no key) and cached in `data/raw/weather.csv`.
3. Run `make train`.

One full season is a few million trips; start with a single year.

## Retraining and promotion (phase 2)

### The weekly flow

`velocast.pipeline` is a Prefect flow served on a cron schedule (Monday 03:00, Montréal time):

1. **ingest**: rebuild the hourly table from the trip files in `VELOCAST_TRIPS_DIR` (retried twice on failure)
2. **validate**: hard checks stop the run before anything is trained: missing columns, null values, negative counts, impossible temperatures, duplicated station-hours, too few rows or stations. Softer signals (stale data, last week's volume under half of the recent median) are logged as warnings
3. **train**: evaluates on the holdout, registers the version as `@challenger` and writes the evaluation onto the version as tags
4. **report**: a markdown summary in the Prefect UI, and in Slack or Teams when `VELOCAST_WEBHOOK_URL` is set

```bash
make retrain                                  # one run now, local
python -m velocast.pipeline serve             # keep it running on the schedule
```

### The evaluation gate

A challenger is only eligible for production if:

- its holdout RMSE is at least 1% lower than the champion's RMSE **on the same holdout** (`VELOCAST_MIN_IMPROVEMENT`)
- its RMSE is at most 90% of the naive baseline (`VELOCAST_MAX_BASELINE_RATIO`)

The very first model is promoted automatically, since the API needs something to serve. After that, `VELOCAST_PROMOTION_MODE=manual` (default) leaves eligible versions waiting for approval, and `auto` promotes them straight away.

### Promotion and rollback

Promotion only reads the tags written at training time, so it needs neither the data nor a big machine. It runs as the **promote-model** GitHub Actions workflow in the `production` environment: with required reviewers set on that environment, nobody can move `@champion` without an approval, and every promotion is recorded on the run and on the model version (`promoted_by`, `promoted_at`).

```bash
velocast-promote --dry-run          # what would happen to the current @challenger
velocast-promote                    # promote it if it passes the gate
velocast-promote --version 7 --force
velocast-promote --rollback         # @previous goes back to @champion
```

The API checks the registry every `VELOCAST_RELOAD_SECONDS` and swaps in the new champion without a restart. On a live test, a promotion and then a rollback both reached the running service within one polling interval, and requests kept returning 200 while the models were being swapped.

### CI for the model

| Workflow | Trigger | What it does |
|---|---|---|
| `ci` | every push and PR | lint, 38 tests, builds the Docker images |
| `model-check` | PRs touching model code | retrains on the fixed sample and fails if RMSE or MAE are more than 5% worse than `ci/reference_metrics.json` |
| `promote-model` | manual, with approval | promotes or rolls back `@champion` |
| `retrain-now` | manual | starts an extra run of the Prefect deployment |

After an intended model change, run `python scripts/check_model.py --update` and commit the new reference.

## Running on AWS (phase 3)

### What gets deployed

```
                        GitHub (main)
          push ──> deploy.yml: test, build, push to ECR, bump tags
                              │ commit
                              v
                 ArgoCD (app of apps) ─────────> KEDA (Helm)
                              │
   ┌──────────────────── EKS, namespace velocast ─────────────────────┐
   │                                                                   │
   │  velocast-api (HPA 2..6) ──POST /batch──> S3 batch/inputs         │
   │        │                         └──────> SQS velocast-batch      │
   │        │                                        │  queue depth    │
   │        │                       KEDA ScaledObject ┘  (0..10 pods)  │
   │        │                                        v                 │
   │        │                         velocast-worker ──> S3 results   │
   │        v                                                          │
   │  velocast-mlflow ──> RDS PostgreSQL (registry) + S3 mlflow/       │
   │        ^                                                          │
   │  velocast-retrain CronJob (Mon 03:00) runs the Prefect flow       │
   └───────────────────────────────────────────────────────────────────┘
        failed jobs x3 ──> SQS DLQ ──> CloudWatch alarm
```

| Piece | Where | Notes |
|---|---|---|
| VPC, EKS, node group | `infra/terraform` | 2 AZs, one NAT gateway, S3 gateway endpoint |
| SQS queue + DLQ | `storage.tf` | 3 attempts, then the DLQ; alarm when the DLQ is not empty |
| S3, ECR, RDS | `storage.tf`, `database.tf` | private, encrypted, immutable image tags |
| IAM | `pod_identity.tf` | one role per workload through **EKS Pod Identity**, no keys anywhere |
| CI access | `github_oidc.tf` | GitHub OIDC role that can only push to the three ECR repos, only from main |
| ArgoCD | `bootstrap.tf` | installed by Terraform, then manages everything else from `deploy/` |
| Workloads | `deploy/base` | API, worker, MLflow, retrain CronJob, HPA, PDB, NetworkPolicies |
| KEDA | `deploy/argocd/apps/keda.yaml` | official chart, operator bound to a read-only SQS role |

Every pod runs as non-root with a read-only root filesystem and no Linux capabilities. Inbound traffic is denied by default in the namespace. Checkov reports 0 failed checks on the Terraform and the manifests; the few skips are listed with their reason in `.checkov.yaml`.

### The batch path

```bash
curl -X POST localhost:8000/batch -H 'content-type: application/json' -d '{"items": [...]}'
# 202 {"job_id": "3f9c...", "status": "pending", "status_url": "/batch/3f9c..."}
curl localhost:8000/batch/3f9c...
# {"status": "done", "result_uri": "s3://.../batch/results/3f9c....parquet", "download_url": "https://..."}
```

- Rows go to S3 and only a pointer goes on the queue, so a 50,000-row job is a 200-byte message.
- KEDA asks for one worker per 5 waiting jobs, up to 10, and goes back to **zero** after 2 minutes of empty queue.
- On scale-in, a worker finishes its current job before exiting (SIGTERM handling, 330 s grace period).
- Bad input is written to `batch/errors/` and dropped; any other failure is retried by SQS, then parked in the DLQ.

### First deployment

Needs: an AWS account, the AWS CLI signed in, Terraform 1.9+, kubectl.

```bash
cp infra/terraform/terraform.tfvars.example infra/terraform/terraform.tfvars   # set github_repo
make tf-init tf-apply            # about 20 minutes, mostly EKS and RDS
make kubeconfig
```

Then in GitHub, under Settings > Secrets and variables > Actions > Variables, add `AWS_DEPLOY_ROLE_ARN`, `ECR_REGISTRY` (both from `terraform output`) and `AWS_REGION`. Run the **deploy** workflow once by hand: it pushes the first images and commits their tags, and ArgoCD rolls everything out.

```bash
make data upload-data            # or put real BIXI files in data/raw first
kubectl -n velocast create job --from=cronjob/velocast-retrain first-train
make api-forward                 # API on localhost:8000
make argocd-ui                   # ArgoCD on localhost:8080
python scripts/load_batch.py --jobs 60 --wait
kubectl -n velocast get deploy velocast-worker -w    # watch 0 -> 10 -> 0
```

### Cost and teardown

Rough on-demand prices in ca-central-1 at the time of writing, to check against the AWS pricing pages: the EKS control plane is about 0.10 USD an hour, two t3.medium nodes about 0.10, the NAT gateway about 0.05 plus traffic, and RDS db.t4g.micro about 0.02. That is roughly **0.27 USD an hour, or 6.50 a day** with the cluster idle. Workers cost nothing when the queue is empty.

**Run `make tf-destroy` at the end of every session.** Phase 5 adds Spot nodes and measures the real numbers.

### Infra CI

| Workflow | Trigger | What it does |
|---|---|---|
| `infra` | PRs touching `infra/` or `deploy/` | `terraform fmt` and `validate`, renders the overlay and checks it with kubeconform (including the KEDA and ArgoCD CRDs), Checkov |
| `deploy` | merge to main touching the app | tests, builds and pushes 3 images to ECR with OIDC, commits the new tags for ArgoCD |

Before pushing Terraform changes, run `terraform fmt -recursive infra/terraform`.

## Training details

- **Split:** the last 4 weeks are held out. Nothing from that period is seen during fitting.
- **Baseline:** mean departures for the same station, weekend flag and hour of day. A model that can't beat this isn't worth deploying.
- **Model:** scikit-learn `HistGradientBoostingRegressor` with a Poisson loss, target-encoded station, calendar features (including Québec statutory holidays) and weather.
- **Champion comparison:** the current `@champion` is scored on the same holdout, so the comparison in the gate is like for like.
- **Refit:** after evaluation the model is refit on all data before registration (`--no-refit` to skip).

Results on the synthetic sample (40 stations, April to October), so only useful as a sanity check:

| | Holdout RMSE | MAE |
|---|---|---|
| Baseline | 2.33 | 1.51 |
| VeloCast | 1.05 | 0.66 |

Local API latency for one prediction, measured with 200 sequential requests: p50 14 ms, p95 21 ms. A batch of 500 predictions takes about 22 ms.

## Serving details

- `/health` is the liveness probe, `/ready` the readiness probe: the pod only gets traffic once a model is loaded.
- The model is loaded from `models:/velocast-demand@champion`. If MLflow is unreachable it falls back to a local file (`VELOCAST_LOCAL_MODEL`), so a registry outage does not take the API down.
- Timestamps with an offset are converted to Montréal time; naive ones are treated as local.
- Every request is logged as one JSON line with a request id and latency, ready to ship to CloudWatch.
- The API image uses `mlflow-skinny` instead of full MLflow and runs as a non-root user.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `MLFLOW_TRACKING_URI` | local sqlite | Tracking server and registry |
| `VELOCAST_MODEL_NAME` | `velocast-demand` | Registered model name |
| `VELOCAST_MODEL_ALIAS` | `champion` | Alias the API serves |
| `VELOCAST_DATA_DIR` | `./data` | Raw and processed data |
| `VELOCAST_LOCAL_MODEL` | `./artifacts/model.joblib` | Fallback model file |
| `VELOCAST_PROMOTION_MODE` | `manual` | `manual` or `auto` promotion after training |
| `VELOCAST_MIN_IMPROVEMENT` | `0.01` | Required RMSE gain over the champion |
| `VELOCAST_MAX_BASELINE_RATIO` | `0.9` | Maximum RMSE as a share of the baseline |
| `VELOCAST_RELOAD_SECONDS` | `0` (off) | How often the API checks for a new champion |
| `VELOCAST_TRIPS_DIR` | `data/raw/bixi` | Where the flow reads new trip files |
| `VELOCAST_RETRAIN_CRON` | `0 3 * * 1` | Retraining schedule (Montréal time) |
| `VELOCAST_WEBHOOK_URL` | unset | Slack or Teams webhook for run reports |
| `VELOCAST_QUEUE_URL` | unset | SQS queue for batch jobs (enables `/batch`) |
| `VELOCAST_BATCH_BUCKET` | unset | S3 bucket for batch inputs and results |

## Roadmap

- [x] **Phase 1:** ingestion, training with MLflow, FastAPI service, Docker, CI
- [x] **Phase 2:** data validation, weekly Prefect retraining, evaluation gate, approved promotion and rollback in GitHub Actions, hot reload in the API, model regression check on PRs
- [x] **Phase 3:** EKS with Terraform, SQS batch path scaled by KEDA from zero, EKS Pod Identity, GitOps with ArgoCD, deploy through GitHub OIDC
- [ ] **Phase 4:** Prometheus and Grafana dashboards, prediction logging to S3, drift checks
- [ ] **Phase 5:** Spot nodes, scale to zero, cost per 1,000 predictions before and after

## Data licence

Trip data: BIXI Montréal, published under the Creative Commons Attribution licence. Weather: Open-Meteo.

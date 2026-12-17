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

MLflow UI: http://localhost:5000. Prefect UI: http://localhost:4200. API docs: http://localhost:8000/docs. Grafana: http://localhost:3000. Prometheus: http://localhost:9090.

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
| `ci` | every push and PR | lint, 74 tests, checks generated alerts and dashboard, builds the Docker images |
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

With the phase 3 setup the idle environment costs about **6.25 USD a day**; phase 5 brings that to 5.20, or 2.54 asleep (details in the Cost section below).

**Run `make sleep` or `make tf-destroy` at the end of every session.**

### Infra CI

| Workflow | Trigger | What it does |
|---|---|---|
| `infra` | PRs touching `infra/` or `deploy/` | `terraform fmt` and `validate`, renders the overlay and checks it with kubeconform (including the KEDA and ArgoCD CRDs), Checkov |
| `deploy` | merge to main touching the app | tests, builds and pushes 3 images to ECR with OIDC, commits the new tags for ArgoCD |

Before pushing Terraform changes, run `terraform fmt -recursive infra/terraform`.

## Monitoring (phase 4)

### Three layers

| Layer | What | Where it shows |
|---|---|---|
| **Service** | request rate, 5xx ratio, p50/p95/p99 latency per route, inference time, model version served, hot reloads | Prometheus scrapes `/metrics` every 15 s |
| **Batch** | jobs by outcome, queue wait, rows, worker replicas from KEDA | worker pods expose metrics on port 9100 |
| **Model** | input and prediction distributions, unknown stations, drift (PSI) per feature, live RMSE against real trips | `/metrics` live, plus a daily job that pushes to the Pushgateway |

Everything is on one Grafana dashboard (`VeloCast`), loaded automatically in both the docker compose stack and on EKS.

### Prediction logging

Every prediction (inputs, output, model version, request or job id) is buffered in memory and written by a background thread to S3 as Parquet, partitioned by day and hour (`predictions/dt=2026-07-10/hour=17/part-*.parquet`). A request never waits on S3. If S3 is unavailable, the buffer is capped and the overflow is dropped and counted, so a logging outage can never take down serving. On a live test with 13,440 predictions, every row reached the log. Logs move to S3 Infrequent Access after 30 days and are deleted after 180.

### Drift and live accuracy

Each trained model stores a **reference profile** of its training data in MLflow (quantile bins for weather, hour and weekday mix, station mix, prediction distribution, holdout RMSE). The daily `velocast-monitor` job:

1. reads the last 7 days of prediction logs
2. computes the **PSI** of each feature against the champion's profile (under 0.1 stable, 0.1 to 0.25 moderate, above 0.25 significant)
3. joins the predictions with the real departures published by the last retrain, and reports **live RMSE, MAE and bias** compared with the holdout RMSE
4. writes a report to S3 and pushes the numbers to the Pushgateway

On a live run with the synthetic data, two things showed up as they should. Traffic from late October was flagged on temperature (PSI 5.2) against a model trained mostly on spring and summer: a real seasonal shift, not a bug. Live accuracy stayed fine (0.90x the holdout RMSE). After a simulated cold snap (the same station-hours, 15 degrees colder), the prediction distribution moved as well (PSI 0.90) and live RMSE rose to 1.23x the holdout, with a negative bias: the model was now under-predicting.

```bash
make monitor        # locally, on data/prediction_logs
```

### Alerts

Defined once in `scripts/gen_monitoring.py`, which writes both the plain Prometheus rules (docker compose) and the `PrometheusRule` (EKS). CI fails if the generated files are out of date, and every PromQL expression is checked by a parser.

| Alert | Fires when |
|---|---|
| VelocastApiDown | no API target up for 5 min |
| VelocastApiHighErrorRate | 5xx above 1% for 10 min |
| VelocastPredictLatencyHigh | p95 of `/predict` above 300 ms for 10 min |
| VelocastBatchJobsFailing | any failed batch job in 30 min |
| VelocastBatchBacklog | p90 queue wait above 10 min |
| VelocastFeatureDrift | any feature PSI above 0.25 |
| VelocastAccuracyDegraded | live RMSE more than 1.3x the holdout |
| VelocastUnknownStations | over 5% of predictions for unseen stations |
| VelocastMonitorStale | the drift job has not succeeded in 2 days |
| VelocastPredictionLogDropping | prediction log rows dropped for 15 min |

The CloudWatch alarm on the dead-letter queue from phase 3 covers the case where workers are not running at all.

### On EKS

ArgoCD installs kube-prometheus-stack (Prometheus, Alertmanager, Grafana, kube-state-metrics) and the Pushgateway. The API is scraped through a `ServiceMonitor`, the workers through a `PodMonitor` (they have no Service since they scale to zero), and a NetworkPolicy lets only the monitoring namespace reach the worker metrics port. Terraform creates a random Grafana admin password instead of the chart's well-known default.

```bash
kubectl -n monitoring port-forward svc/kube-prometheus-stack-grafana 3000:80
terraform -chdir=infra/terraform output -raw grafana_admin_password
kubectl -n velocast create job --from=cronjob/velocast-monitor monitor-now
```

## Cost (phase 5)

### What changed

| Change | Where | Effect |
|---|---|---|
| **Karpenter** with a Spot-first `jobs` NodePool | `infra/terraform/karpenter.tf`, `deploy/platform/karpenter` | batch workers, retrain and monitor jobs get Spot nodes only while they run; nodes are removed one minute after they empty, so the pool sits at **zero nodes** between jobs |
| Many instance types (c and m, generation 6+, large to 2xlarge) | `nodepools.yaml` | more Spot pools, fewer interruptions, automatic on-demand fallback |
| Spot interruption handling | Karpenter interruption queue + idempotent worker | a 2-minute notice drains the node; an unfinished job returns to SQS and is redone, and since results are written by job id a retry is harmless |
| `burst` NodePool | `nodepools.yaml` | on-demand nodes only for API peaks that do not fit on the system nodes |
| **NAT instance** (fck-nat on t4g.nano) instead of the managed NAT gateway | `network.tf`, `nat_mode = "instance"` | about 0.006 USD an hour instead of 0.05; switch back with `nat_mode = "gateway"` |
| **Sleep mode** | `scripts/env.sh`, `make sleep` / `make wake` | Karpenter nodes removed, system nodes to 0, RDS stopped; back in 5 to 10 minutes |
| **OpenCost** + dashboard row | `deploy/argocd/apps/platform.yaml` | live cluster cost per hour, cost by NodePool, Spot vs on-demand nodes, and live **cost per 1,000 predictions** |
| Two cost alerts | `scripts/gen_monitoring.py` | batch nodes stuck on on-demand for an hour; Spot nodes up for 30 minutes with no work |

### Cost per 1,000 predictions, before and after

`scripts/benchmark.py` measured the model on one vCPU: **110,555 batch rows per second** and 73 single-row API requests per second (p50 13.8 ms). `velocast-cost` combines that with AWS prices for ca-central-1 (`infra/cost/prices.json`, gathered December 2026) for three traffic levels. "Before" is the phase 3 platform: a fixed on-demand node group that has to be sized for the daily peak, and a managed NAT gateway.

| Traffic per day | Before: per day | After: per day | Before: per 1k | After: per 1k | Saving |
|---|---|---|---|---|---|
| Pilot: 10k online + nightly forecast of 1,000 stations x 7 days | $6.25 | $5.20 | $0.03514 | $0.02922 | 17% |
| City: 1M online + 5M batch | $6.25 | $5.20 | $0.00104 | $0.00087 | 17% |
| Large: 20M online + 200M batch | $16.28 | $9.78 | $0.00007 | $0.00004 | 40% |

Full breakdown in `ci/cost_report.md`. Regenerate with `make benchmark cost` after a model or price change.

What the numbers say:

- **Inference itself is almost free.** A nightly forecast for 1,000 stations over 7 days is 168,000 rows: about 1.5 seconds of one vCPU. Even 200 million batch rows a day need well under an hour of a Spot node. Spot saves around 65% on that compute, but at small volumes that is cents.
- **Fixed platform costs dominate** until traffic is large: the EKS control plane, two always-on system nodes, NAT and RDS are over 95% of the bill for the pilot and city cases. Replacing the NAT gateway is the biggest single saving there.
- **At large volume, autoscaling is what matters.** Without an autoscaler, the phase 3 node group has to hold the peak all day (11 nodes). With Karpenter, peak API capacity exists only during peak hours and batch runs on Spot, which cuts the daily bill by 40%.

### When nobody is using it

| State | Per day | Per 30 days |
|---|---|---|
| running, no traffic | $5.20 | $156 |
| asleep (`make sleep`) | $2.54 | $76 |
| destroyed (`make tf-destroy`) | $0 | $0 |

Asleep, the EKS control plane is most of what is left; for breaks longer than a few days, destroy and recreate.

### Considered and not done

- **Aurora Serverless v2 with scale to zero** for MLflow's database: the API and workers check the registry every 30 to 60 seconds for a new champion, which would keep it awake. db.t4g.micro at about 13 USD a month is cheaper than fighting that.
- **Interface VPC endpoints** for ECR, SQS and STS instead of NAT: at about 0.01 USD an hour each, per AZ, they would cost more than the NAT instance.
- **Graviton (arm64) nodes**: about 20% cheaper, but needs multi-architecture images for the API, trainer and MLflow. A good next step.
- **Savings Plans or Reserved Instances** for the two system nodes: worth it only for an environment that runs all year.

## Automation

Everything that used to need a person, except the decisions that should.

| # | What | How | Where |
|---|---|---|---|
| 1 | **Office hours** for AWS | GitHub Actions puts the environment to sleep at 23:00 and wakes it at 08:00 on weekdays (Montréal time); AWS Budgets emails at 80% of the monthly budget and when the forecast passes 100% | `schedule-env.yml`, `automation.tf` |
| 2 | **Retrain on drift** | Alertmanager sends `VelocastFeatureDrift` to the autopilot, which starts a retrain Job from the CronJob; at most one per 24 h | `src/velocast/autopilot.py`, `deploy/base/autopilot.yaml` |
| 3 | **Roll back on bad accuracy** | on `VelocastAccuracyDegraded` the autopilot restores `@previous` (live within a minute) and starts a retrain | same |
| 4 | **Canary releases** | the API is an Argo Rollout: new images go to part of the pods, Prometheus checks the canary's model status, error rate and p95 latency five times, and a failure aborts and rolls back | `deploy/base/api.yaml`, `canary-analysis.yaml` |
| 5 | **New data** | on the 2nd of each month, `velocast-fetch` reads the Montréal open data portal (CKAN API), uploads new or updated BIXI files to S3 and starts a retrain | `src/velocast/fetch.py`, `deploy/base/fetch.yaml` |
| 6 | **Infra review** | each infra PR gets an Infracost comment with the monthly cost difference and, with remote state, the `terraform plan` | `infra-plan.yml` |
| 7 | **Dependencies and prices** | Renovate opens weekly PRs for charts, providers, actions and Python packages, and pins the ranges left in the ArgoCD apps; every Monday a workflow refreshes AWS prices and the cost report and opens a PR | `renovate.json`, `refresh-prices.yml` |
| 8 | **Image scanning** | Trivy scans every image before the push; a fixable CRITICAL vulnerability stops the release | `deploy.yml`, `.trivyignore` |

### Guard rails on the autopilot

An automation that loops is worse than none, so the autopilot is deliberately cautious:

- one automatic retrain per 24 hours, and one automatic rollback per 24 hours, so two bad models can never be swapped back and forth
- no rollback if the champion has served for more than 14 days: the previous model is older still, so it only retrains
- new versions from a retrain still go through the evaluation gate and the approval workflow before production
- `VELOCAST_AUTOPILOT_DRY_RUN=true` logs every decision without acting, which is how to start
- every decision is logged, counted (`velocast_autopilot_actions_total`), listed at `/history` and sent to Slack or Teams if a `velocast-notifications` secret holds `VELOCAST_WEBHOOK_URL`
- least privilege: its Kubernetes role can read one CronJob and create Jobs, nothing else, and only the monitoring namespace can reach it

### Setup

GitHub repository variables, all from `terraform output`: `AWS_OPS_ROLE_ARN`, `AWS_PLAN_ROLE_ARN`, `VELOCAST_CLUSTER`, `VELOCAST_NODEGROUP`, `VELOCAST_DB_ID`, `AWS_REGION`, plus `TF_STATE_BUCKET` once the state is in S3. Secret: `INFRACOST_API_KEY`. Install the Renovate GitHub app on the repository. In `terraform.tfvars`, set `budget_email` to turn the budget on. Set `ENV_SCHEDULE_ENABLED` to `false` to pause the office hours.

Code changes go out as canaries; model changes go through the gate, an approval, and automatic rollback if live accuracy drops. Both paths can undo themselves.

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
| `VELOCAST_PREDICTION_LOG_BUCKET` | `VELOCAST_DATA_BUCKET` | S3 bucket for prediction logs |
| `VELOCAST_PREDICTION_LOG_DIR` | unset | local folder for prediction logs instead of S3 |
| `VELOCAST_PREDICTION_LOG_SAMPLE` | `1.0` | share of requests to log |
| `VELOCAST_PUSHGATEWAY_URL` | unset | where velocast-monitor pushes its results |

## Roadmap

- [x] **Phase 1:** ingestion, training with MLflow, FastAPI service, Docker, CI
- [x] **Phase 2:** data validation, weekly Prefect retraining, evaluation gate, approved promotion and rollback in GitHub Actions, hot reload in the API, model regression check on PRs
- [x] **Phase 3:** EKS with Terraform, SQS batch path scaled by KEDA from zero, EKS Pod Identity, GitOps with ArgoCD, deploy through GitHub OIDC
- [x] **Phase 4:** Prometheus metrics, Grafana dashboard, 10 alert rules, prediction logging to S3, daily drift (PSI) and live accuracy checks
- [x] **Phase 5:** Karpenter with Spot from zero, NAT instance, sleep mode, OpenCost, measured throughput and cost per 1,000 predictions before and after
- [x] **Automation:** office hours and budget alerts, drift-triggered retraining, automatic rollback, canary releases, monthly data fetch, plan and cost on PRs, Renovate, weekly price refresh, Trivy

## Data licence

Trip data: BIXI Montréal, published under the Creative Commons Attribution licence. Weather: Open-Meteo.

## Licence

Code under the MIT licence (see `LICENSE`). Trip data: BIXI Montréal, Creative Commons Attribution. Weather: Open-Meteo.

# VeloCast

Hourly demand forecasting for BIXI Montréal bike stations, built the way a production ML service is built: versioned training, a model registry with a promotion gate, a containerized inference API, and (in later phases) event-driven scaling on EKS, monitoring and cost tracking.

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

## Architecture (phase 1)

```
BIXI trip CSVs ──┐
                 ├── velocast-ingest ──> hourly_station_demand.parquet
Open-Meteo ──────┘                               │
                                                 v
                                          velocast-train
                                   (baseline, holdout, gate)
                                                 │
                                                 v
                                   MLflow tracking + registry
                                   velocast-demand@champion
                                                 │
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
docker compose up -d mlflow
docker compose run --rm --build trainer
docker compose up -d --build api
```

MLflow UI is on http://localhost:5000 and the API docs on http://localhost:8000/docs.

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

## Training details

- **Split:** the last 4 weeks are held out. Nothing from that period is seen during fitting.
- **Baseline:** mean departures for the same station, weekend flag and hour of day. A model that can't beat this isn't worth deploying.
- **Model:** scikit-learn `HistGradientBoostingRegressor` with a Poisson loss, target-encoded station, calendar features (including Québec statutory holidays) and weather.
- **Promotion gate:** the new version is scored on the same holdout as the current `@champion`. It takes the alias only if its RMSE is lower; otherwise it is registered as `@challenger` and the API keeps serving the old one.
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

## Roadmap

- [x] **Phase 1:** ingestion, training with MLflow, promotion gate, FastAPI service, Docker, CI
- [ ] **Phase 2:** scheduled retraining with Prefect, model promotion through GitHub Actions
- [ ] **Phase 3:** EKS with Terraform, SQS batch path scaled by KEDA, EKS Pod Identity, ArgoCD
- [ ] **Phase 4:** Prometheus and Grafana dashboards, prediction logging to S3, drift checks
- [ ] **Phase 5:** Spot nodes, scale to zero, cost per 1,000 predictions before and after

## Data licence

Trip data: BIXI Montréal, published under the Creative Commons Attribution licence. Weather: Open-Meteo.

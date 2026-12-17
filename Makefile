TF := terraform -chdir=infra/terraform

.PHONY: fetch prices sleep wake cost benchmark tf-init tf-plan tf-apply tf-destroy kubeconfig upload-data argocd-ui api-forward install data ingest validate train retrain promote rollback monitor model-check serve test up train-docker down clean

export MLFLOW_DISABLE_TELEMETRY=true
export DO_NOT_TRACK=true
export PREFECT_SERVER_ANALYTICS_ENABLED=false

install:
	pip install -e ".[train,serve,orchestrate,dev]"

# Synthetic data in the real BIXI layout (works offline)
data:
	python scripts/make_sample_data.py --out data/raw
	velocast-ingest --trips-dir data/raw/bixi --weather-csv data/raw/weather.csv

# Real data: put the BIXI CSVs in data/raw/bixi first; weather comes from Open-Meteo
ingest:
	velocast-ingest --trips-dir data/raw/bixi

validate:
	velocast-validate

train:
	velocast-train

# Full Prefect flow once: ingest, validate, train, report
retrain:
	python -m velocast.pipeline run --skip-ingest

promote:
	velocast-promote

rollback:
	velocast-promote --rollback

# Drift and live accuracy on the last 7 days of local prediction logs
monitor:
	VELOCAST_PREDICTION_LOG_DIR=data/prediction_logs velocast-monitor --days 7 \
		--reference artifacts/reference_profile.json --actuals data/processed/hourly_station_demand.parquet

model-check:
	python scripts/check_model.py

serve:
	uvicorn service.app:app --reload --port 8000

test:
	pytest -q

up:
	docker compose up -d --build mlflow api prefect scheduler prometheus pushgateway grafana

train-docker:
	docker compose run --rm --build trainer

down:
	docker compose down

clean:
	rm -rf artifacts mlruns mlflow.db .pytest_cache

# ---------------------------------------------------------------- AWS (phase 3)

tf-init:
	$(TF) init

tf-plan:
	$(TF) plan

tf-apply:
	$(TF) apply

# Tears everything down. Run it when you stop working on the cluster.
tf-destroy:
	$(TF) destroy

kubeconfig:
	$$($(TF) output -raw configure_kubectl)

upload-data:
	aws s3 sync data/raw "s3://$$($(TF) output -raw data_bucket)/raw/"

argocd-ui:
	@echo "admin password: $$(kubectl -n argocd get secret argocd-initial-admin-secret -o jsonpath='{.data.password}' | base64 -d)"
	kubectl -n argocd port-forward svc/argocd-server 8080:80

api-forward:
	kubectl -n velocast port-forward svc/velocast-api 8000:80

# ---------------------------------------------------------------- cost (phase 5)

# Pause the environment (nodes to 0, RDS stopped) and resume it
sleep:
	scripts/env.sh sleep

wake:
	scripts/env.sh wake

benchmark:
	OMP_NUM_THREADS=1 python scripts/benchmark.py

cost:
	velocast-cost --out ci/cost_report.md

# ---------------------------------------------------------------- automation

# Check the open data portal for new BIXI files (no upload)
fetch:
	velocast-fetch --dry-run

# Refresh AWS prices and the cost report (needs AWS credentials)
prices:
	python scripts/refresh_prices.py && velocast-cost --out ci/cost_report.md

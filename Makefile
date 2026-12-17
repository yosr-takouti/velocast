.PHONY: install data ingest validate train retrain promote rollback model-check serve test up train-docker down clean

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

model-check:
	python scripts/check_model.py

serve:
	uvicorn service.app:app --reload --port 8000

test:
	pytest -q

up:
	docker compose up -d --build mlflow api prefect scheduler

train-docker:
	docker compose run --rm --build trainer

down:
	docker compose down

clean:
	rm -rf artifacts mlruns mlflow.db .pytest_cache

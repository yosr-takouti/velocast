.PHONY: install data ingest train serve test up train-docker down clean

export MLFLOW_DISABLE_TELEMETRY=true
export DO_NOT_TRACK=true

install:
	pip install -e ".[train,serve,dev]"

# Synthetic data in the real BIXI layout (works offline)
data:
	python scripts/make_sample_data.py --out data/raw
	velocast-ingest --trips-dir data/raw/bixi --weather-csv data/raw/weather.csv

# Real data: put the BIXI CSVs in data/raw/bixi first; weather comes from Open-Meteo
ingest:
	velocast-ingest --trips-dir data/raw/bixi

train:
	velocast-train

serve:
	uvicorn service.app:app --reload --port 8000

test:
	pytest -q

up:
	docker compose up -d --build mlflow api

train-docker:
	docker compose run --rm --build trainer

down:
	docker compose down

clean:
	rm -rf artifacts mlruns mlflow.db .pytest_cache

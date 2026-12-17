"""Measure prediction throughput per vCPU, the input to the cost model.

Pins the model to one thread, so the numbers read as "per vCPU", then times:
  * batch: rows per second through the same code path as the worker
  * online: end-to-end /predict latency through the FastAPI app (in-process)

Usage:
    OMP_NUM_THREADS=1 python scripts/benchmark.py --model artifacts/model.joblib
Writes ci/benchmark.json, which velocast-cost reads.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import sys
import time
from pathlib import Path

import joblib
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--model", default=str(ROOT / "artifacts" / "model.joblib"))
    p.add_argument("--data", default=str(ROOT / "data/processed/hourly_station_demand.parquet"))
    p.add_argument("--out", default=str(ROOT / "ci" / "benchmark.json"))
    args = p.parse_args()

    from velocast.predict import run_model

    model = joblib.load(args.model)
    data = pd.read_parquet(args.data)

    # Batch: 50,000-row jobs, the API maximum, best of 3.
    job = data.sample(50_000, replace=True, random_state=0)
    run_model(model, job.head(100))  # warm-up
    best = min(_timed(lambda: run_model(model, job)) for _ in range(3))
    batch_rps = len(job) / best

    # Online: single-row requests through the real app, no network.
    os.environ.setdefault("VELOCAST_LOCAL_MODEL", args.model)
    os.environ.pop("MLFLOW_TRACKING_URI", None)
    from fastapi.testclient import TestClient

    from service.app import app

    row = data.iloc[0]
    body = {"items": [{"station": row.station, "hour": row.hour.isoformat(),
                       "temperature": float(row.temperature),
                       "precipitation": float(row.precipitation),
                       "wind_speed": float(row.wind_speed)}]}
    with TestClient(app) as client:
        for _ in range(20):
            client.post("/predict", json=body)
        lat = sorted(_timed(lambda: client.post("/predict", json=body)) for _ in range(500))
    p50, p95 = lat[250], lat[475]

    result = {
        "machine": platform.processor() or platform.machine(),
        "threads": os.getenv("OMP_NUM_THREADS", "all"),
        "batch_rows_per_second_per_vcpu": round(batch_rps),
        "online_single_row_p50_ms": round(p50 * 1000, 2),
        "online_single_row_p95_ms": round(p95 * 1000, 2),
        # One request at a time per vCPU (uvicorn with one process per pod).
        "online_requests_per_second_per_vcpu": round(1 / p50),
    }
    Path(args.out).write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))


def _timed(fn) -> float:
    t0 = time.perf_counter()
    fn()
    return time.perf_counter() - t0


if __name__ == "__main__":
    main()

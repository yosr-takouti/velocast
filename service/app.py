"""VeloCast inference API.

    GET  /health   liveness: the process is up
    GET  /ready    readiness: a model is loaded (Kubernetes routes traffic only then)
    GET  /model    which model version is serving and where it came from
    POST /predict  hourly departures for one or more (station, hour) pairs
    POST /batch    queue a large job on SQS (up to 50,000 rows), returns 202
    GET  /batch/id status of a queued job, with a download link when done
    GET  /metrics  Prometheus metrics

When VELOCAST_RELOAD_SECONDS is set, the service checks the registry on that
interval and swaps in the new @champion without a restart, so a promotion
(or a rollback) reaches production within a minute and with no dropped
requests.

Run locally:
    uvicorn service.app:app --reload
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime

import pandas as pd
from fastapi import FastAPI, HTTPException, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field

from velocast import __version__, metrics
from velocast.batch import BatchConfig
from velocast.batch import clients as batch_clients
from velocast.batch import status as job_status
from velocast.batch import submit as submit_job
from velocast.config import get_settings
from velocast.model_store import LoadedModel, champion_version, load_model
from velocast.predict import run_model, to_output
from velocast.prediction_log import PredictionLogger

MAX_BATCH = 1000  # synchronous /predict
MAX_BATCH_JOB = 50_000  # queued /batch

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("velocast.api")


class PredictionItem(BaseModel):
    station: str = Field(min_length=1, examples=["Métro Mont-Royal (Rivard / du Mont-Royal)"])
    hour: datetime = Field(description="Local Montréal time, truncated to the hour")
    temperature: float = Field(ge=-50, le=50, description="Degrees Celsius")
    precipitation: float = Field(ge=0, le=200, description="Millimetres in the hour")
    wind_speed: float = Field(ge=0, le=200, description="km/h at 10 m")


class PredictRequest(BaseModel):
    items: list[PredictionItem] = Field(min_length=1, max_length=MAX_BATCH)


class Prediction(BaseModel):
    station: str
    hour: datetime
    expected_departures: float


class PredictResponse(BaseModel):
    model_version: str
    predictions: list[Prediction]


state: dict = {"model": None, "stations": frozenset(), "logger": None}
batch_state: dict = {}


def _serve(model: LoadedModel) -> None:
    state["stations"] = metrics.known_stations(model.pipeline)
    state["model"] = model
    metrics.set_model_info(model.version, model.source)


def refresh_model() -> bool:
    """Load the registry's current version if it differs from the one being
    served. Returns True when the model was swapped."""
    settings = get_settings()
    current = state["model"]
    try:
        latest = champion_version(settings)
    except Exception as exc:  # noqa: BLE001  registry unreachable: keep serving
        log.warning(json.dumps({"event": "reload_check_failed", "error": str(exc)}))
        return False
    if latest is None or (current is not None and current.version == latest):
        return False
    new = load_model(settings)
    _serve(new)  # a single reference swap, safe for in-flight requests
    metrics.MODEL_RELOADS.inc()
    log.info(json.dumps({
        "event": "model_reloaded",
        "from_version": current.version if current else None,
        "to_version": new.version,
    }))
    return True


async def _reload_loop(interval: float) -> None:
    while True:
        await asyncio.sleep(interval)
        await asyncio.to_thread(refresh_model)


@asynccontextmanager
async def lifespan(_: FastAPI):
    try:
        _serve(load_model(get_settings()))
        m = state["model"]
        log.info(json.dumps({"event": "model_loaded", "source": m.source, "version": m.version}))
    except FileNotFoundError as exc:
        # Stay up so /health answers; /ready will report not ready.
        log.error(json.dumps({"event": "model_missing", "error": str(exc)}))

    state["logger"] = PredictionLogger.from_env()
    interval = float(os.getenv("VELOCAST_RELOAD_SECONDS", "0"))
    reloader = asyncio.create_task(_reload_loop(interval)) if interval > 0 else None
    yield
    if reloader:
        reloader.cancel()
    if state["logger"] is not None:
        state["logger"].close()  # flush what is buffered before the pod exits
        state["logger"] = None
    state["model"] = None


app = FastAPI(title="VeloCast", version=__version__, lifespan=lifespan)


@app.middleware("http")
async def access_log(request: Request, call_next):
    request_id = request.headers.get("x-request-id", uuid.uuid4().hex)
    request.state.request_id = request_id
    start = time.perf_counter()
    response = await call_next(request)
    elapsed = time.perf_counter() - start
    latency_ms = elapsed * 1000
    response.headers["x-request-id"] = request_id
    route = getattr(request.scope.get("route"), "path", "unmatched")
    if route != "/metrics":
        metrics.HTTP_REQUESTS.labels(request.method, route, str(response.status_code)).inc()
        metrics.HTTP_LATENCY.labels(route).observe(elapsed)
    log.info(json.dumps({
        "event": "request",
        "request_id": request_id,
        "method": request.method,
        "path": request.url.path,
        "status": response.status_code,
        "latency_ms": round(latency_ms, 2),
    }))
    return response


@app.get("/metrics", include_in_schema=False)
def prometheus_metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/ready")
def ready() -> dict:
    if state["model"] is None:
        raise HTTPException(status_code=503, detail="model not loaded")
    return {"status": "ready"}


@app.get("/model")
def model_info() -> dict:
    m = state["model"]
    if m is None:
        raise HTTPException(status_code=503, detail="model not loaded")
    s = get_settings()
    return {"name": s.model_name, "alias": s.model_alias, "version": m.version, "source": m.source}


@app.post("/predict", response_model=PredictResponse)
def predict(req: PredictRequest, request: Request) -> PredictResponse:
    m = state["model"]
    if m is None:
        raise HTTPException(status_code=503, detail="model not loaded")

    frame = pd.DataFrame([item.model_dump() for item in req.items])
    t0 = time.perf_counter()
    x, preds = run_model(m.pipeline, frame)
    metrics.observe_predictions("online", x, preds, time.perf_counter() - t0, state["stations"])
    if state["logger"] is not None:
        state["logger"].log(x, preds, m.version, "online",
                            getattr(request.state, "request_id", ""))
    out = to_output(x, preds)
    return PredictResponse(
        model_version=m.version,
        predictions=[Prediction(**row) for row in out.to_dict(orient="records")],
    )


# ---------------------------------------------------------------- batch jobs


class BatchRequest(BaseModel):
    items: list[PredictionItem] = Field(min_length=1, max_length=MAX_BATCH_JOB)


class BatchAccepted(BaseModel):
    job_id: str
    status: str
    status_url: str


def _batch():
    cfg = BatchConfig.from_env()
    if cfg is None:
        raise HTTPException(status_code=503, detail="batch queue not configured")
    if "clients" not in batch_state:
        batch_state["clients"] = batch_clients(cfg)
    sqs, s3 = batch_state["clients"]
    return cfg, sqs, s3


@app.post("/batch", response_model=BatchAccepted, status_code=202)
def submit_batch(req: BatchRequest) -> BatchAccepted:
    """Queue a large prediction job. Workers pick it up from SQS and write the
    results to S3; poll the status URL for a download link."""
    cfg, sqs, s3 = _batch()
    rows = pd.DataFrame([item.model_dump() for item in req.items])
    job_id = submit_job(cfg, sqs, s3, rows)
    metrics.BATCH_SUBMITTED.inc()
    return BatchAccepted(job_id=job_id, status="pending", status_url=f"/batch/{job_id}")


@app.get("/batch/{job_id}")
def batch_status(job_id: str) -> dict:
    if not job_id.isalnum() or len(job_id) > 64:
        raise HTTPException(status_code=400, detail="invalid job id")
    cfg, _, s3 = _batch()
    result = job_status(cfg, s3, job_id)
    if result["status"] == "unknown":
        raise HTTPException(status_code=404, detail="job not found")
    return result

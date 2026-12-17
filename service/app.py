"""VeloCast inference API.

    GET  /health   liveness: the process is up
    GET  /ready    readiness: a model is loaded (Kubernetes routes traffic only then)
    GET  /model    which model version is serving and where it came from
    POST /predict  hourly departures for one or more (station, hour) pairs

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
from zoneinfo import ZoneInfo

import pandas as pd
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from velocast import __version__
from velocast.config import TIMEZONE, get_settings
from velocast.features import RAW_COLUMNS
from velocast.model_store import LoadedModel, champion_version, load_model

MAX_BATCH = 1000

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


state: dict[str, LoadedModel | None] = {"model": None}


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
    state["model"] = new  # a single reference swap, safe for in-flight requests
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
        state["model"] = load_model(get_settings())
        m = state["model"]
        log.info(json.dumps({"event": "model_loaded", "source": m.source, "version": m.version}))
    except FileNotFoundError as exc:
        # Stay up so /health answers; /ready will report not ready.
        log.error(json.dumps({"event": "model_missing", "error": str(exc)}))

    interval = float(os.getenv("VELOCAST_RELOAD_SECONDS", "0"))
    reloader = asyncio.create_task(_reload_loop(interval)) if interval > 0 else None
    yield
    if reloader:
        reloader.cancel()
    state["model"] = None


app = FastAPI(title="VeloCast", version=__version__, lifespan=lifespan)


@app.middleware("http")
async def access_log(request: Request, call_next):
    request_id = request.headers.get("x-request-id", uuid.uuid4().hex)
    start = time.perf_counter()
    response = await call_next(request)
    latency_ms = (time.perf_counter() - start) * 1000
    response.headers["x-request-id"] = request_id
    log.info(json.dumps({
        "event": "request",
        "request_id": request_id,
        "method": request.method,
        "path": request.url.path,
        "status": response.status_code,
        "latency_ms": round(latency_ms, 2),
    }))
    return response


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


def _to_local(ts: datetime) -> datetime:
    """Timestamps with an offset are converted to Montréal time; naive ones
    are assumed to already be local."""
    if ts.tzinfo is not None:
        return ts.astimezone(ZoneInfo(TIMEZONE)).replace(tzinfo=None)
    return ts


@app.post("/predict", response_model=PredictResponse)
def predict(req: PredictRequest) -> PredictResponse:
    m = state["model"]
    if m is None:
        raise HTTPException(status_code=503, detail="model not loaded")

    frame = pd.DataFrame([item.model_dump() for item in req.items])
    frame["hour"] = pd.to_datetime([_to_local(h) for h in frame["hour"]]).floor("h")
    preds = m.pipeline.predict(frame[RAW_COLUMNS])

    return PredictResponse(
        model_version=m.version,
        predictions=[
            Prediction(station=s, hour=h, expected_departures=round(float(p), 3))
            for s, h, p in zip(frame["station"], frame["hour"], preds, strict=True)
        ],
    )

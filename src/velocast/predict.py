"""Prediction helpers shared by the online API and the batch worker, so both
paths prepare inputs in exactly the same way."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from velocast.config import TIMEZONE
from velocast.features import RAW_COLUMNS


def to_local(ts: datetime) -> datetime:
    """Timestamps with an offset are converted to Montréal time; naive ones
    are assumed to already be local."""
    if ts.tzinfo is not None:
        return ts.astimezone(ZoneInfo(TIMEZONE)).replace(tzinfo=None)
    return ts


def prepare(frame: pd.DataFrame) -> pd.DataFrame:
    missing = [c for c in RAW_COLUMNS if c not in frame.columns]
    if missing:
        raise ValueError(f"missing columns: {missing}")
    out = frame[RAW_COLUMNS].copy()
    hours = [to_local(pd.Timestamp(h).to_pydatetime()) for h in out["hour"]]
    out["hour"] = pd.to_datetime(hours).floor("h")
    out["station"] = out["station"].astype(str)
    for col in ("temperature", "precipitation", "wind_speed"):
        out[col] = pd.to_numeric(out[col], errors="raise").astype(float)
    if out.isna().any().any():
        raise ValueError("null values in input")
    return out


def run_model(pipeline, frame: pd.DataFrame) -> tuple[pd.DataFrame, np.ndarray]:
    """Prepared inputs and non-negative predictions, rounded to 3 decimals."""
    x = prepare(frame)
    return x, np.round(np.clip(pipeline.predict(x), 0, None), 3)


def to_output(x: pd.DataFrame, preds: np.ndarray) -> pd.DataFrame:
    return pd.DataFrame({
        "station": x["station"].to_numpy(),
        "hour": x["hour"].to_numpy(),
        "expected_departures": preds,
    })


def predict_frame(pipeline, frame: pd.DataFrame) -> pd.DataFrame:
    """Returns station, hour and expected_departures for each input row."""
    return to_output(*run_model(pipeline, frame))

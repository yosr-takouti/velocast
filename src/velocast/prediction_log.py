"""Prediction logging: every input and output, kept for drift checks and for
measuring real accuracy once the actual trips are known.

Rows are buffered in memory and written by a background thread as Parquet
files partitioned by day and hour:

    s3://<bucket>/predictions/dt=2026-07-10/hour=17/part-<uuid>.parquet

so a request never waits on S3, and Athena or pandas can read a time window
without scanning everything. If the sink is down, the buffer is capped and
the overflow is dropped (and counted) rather than eating the pod's memory.

Configuration:
    VELOCAST_PREDICTION_LOG_BUCKET   S3 bucket (falls back to VELOCAST_DATA_BUCKET)
    VELOCAST_PREDICTION_LOG_PREFIX   default "predictions/"
    VELOCAST_PREDICTION_LOG_DIR      local folder instead of S3 (dev, tests)
    VELOCAST_PREDICTION_LOG_SAMPLE   fraction of requests to log, default 1.0
"""

from __future__ import annotations

import io
import logging
import os
import random
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

from velocast.metrics import PREDICTION_LOG_FLUSH_ERRORS, PREDICTION_LOG_ROWS

log = logging.getLogger(__name__)

COLUMNS = [
    "logged_at", "request_id", "source", "model_version",
    "station", "hour", "temperature", "precipitation", "wind_speed", "expected_departures",
]


class LocalSink:
    def __init__(self, root: Path):
        self.root = Path(root)

    def write(self, key: str, data: bytes) -> None:
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def list(self, prefix: str) -> list[str]:
        base = self.root / prefix
        if not base.exists():
            return []
        # POSIX keys on every OS, like S3 ("predictions/dt=.../part.parquet")
        return [p.relative_to(self.root).as_posix() for p in base.rglob("*.parquet")]

    def read(self, key: str) -> bytes:
        return (self.root / key).read_bytes()


class S3Sink:
    def __init__(self, bucket: str, client=None):
        import boto3

        self.bucket = bucket
        self.s3 = client or boto3.client("s3")

    def write(self, key: str, data: bytes) -> None:
        self.s3.put_object(Bucket=self.bucket, Key=key, Body=data)

    def list(self, prefix: str) -> list[str]:
        keys, token = [], None
        while True:
            kwargs = {"Bucket": self.bucket, "Prefix": prefix}
            if token:
                kwargs["ContinuationToken"] = token
            resp = self.s3.list_objects_v2(**kwargs)
            keys += [o["Key"] for o in resp.get("Contents", []) if o["Key"].endswith(".parquet")]
            if not resp.get("IsTruncated"):
                return keys
            token = resp["NextContinuationToken"]

    def read(self, key: str) -> bytes:
        return self.s3.get_object(Bucket=self.bucket, Key=key)["Body"].read()


def sink_from_env():
    local = os.getenv("VELOCAST_PREDICTION_LOG_DIR")
    if local:
        return LocalSink(Path(local))
    bucket = os.getenv("VELOCAST_PREDICTION_LOG_BUCKET") or os.getenv("VELOCAST_DATA_BUCKET")
    if bucket:
        return S3Sink(bucket)
    return None


class PredictionLogger:
    def __init__(self, sink, prefix: str = "predictions/", flush_rows: int = 5_000,
                 flush_seconds: float = 60, sample_rate: float = 1.0,
                 max_buffer_rows: int = 200_000):
        self.sink = sink
        self.prefix = prefix
        self.flush_rows = flush_rows
        self.flush_seconds = flush_seconds
        self.sample_rate = sample_rate
        self.max_buffer_rows = max_buffer_rows
        self._buffer: list[pd.DataFrame] = []
        self._rows = 0
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="prediction-log", daemon=True)
        self._thread.start()

    @classmethod
    def from_env(cls) -> PredictionLogger | None:
        sink = sink_from_env()
        if sink is None:
            return None
        return cls(
            sink,
            prefix=os.getenv("VELOCAST_PREDICTION_LOG_PREFIX", "predictions/"),
            sample_rate=float(os.getenv("VELOCAST_PREDICTION_LOG_SAMPLE", "1.0")),
            flush_seconds=float(os.getenv("VELOCAST_PREDICTION_LOG_FLUSH_SECONDS", "60")),
        )

    # ------------------------------------------------------------ writing side

    def log(self, inputs: pd.DataFrame, preds, model_version: str, source: str,
            request_id: str = "") -> None:
        if self.sample_rate < 1.0 and random.random() > self.sample_rate:
            return
        frame = inputs[["station", "hour", "temperature", "precipitation", "wind_speed"]].copy()
        frame.insert(0, "logged_at", pd.Timestamp(datetime.now(UTC)).tz_localize(None))
        frame.insert(1, "request_id", request_id)
        frame.insert(2, "source", source)
        frame.insert(3, "model_version", str(model_version))
        frame["expected_departures"] = list(preds)

        with self._lock:
            if self._rows + len(frame) > self.max_buffer_rows:
                PREDICTION_LOG_ROWS.labels("dropped").inc(len(frame))
                return
            self._buffer.append(frame)
            self._rows += len(frame)
            full = self._rows >= self.flush_rows
        if full:
            self._wake.set()

    def flush(self) -> int:
        with self._lock:
            if not self._buffer:
                return 0
            frames, self._buffer, self._rows = self._buffer, [], 0
        data = pd.concat(frames, ignore_index=True)[COLUMNS]
        written = 0
        for (day, hour), part in data.groupby(
            [data["logged_at"].dt.strftime("%Y-%m-%d"), data["logged_at"].dt.hour]
        ):
            key = f"{self.prefix}dt={day}/hour={hour:02d}/part-{uuid.uuid4().hex}.parquet"
            buf = io.BytesIO()
            part.to_parquet(buf, index=False)
            try:
                self.sink.write(key, buf.getvalue())
                written += len(part)
                PREDICTION_LOG_ROWS.labels("written").inc(len(part))
            except Exception as exc:  # noqa: BLE001  never break serving over logging
                PREDICTION_LOG_FLUSH_ERRORS.inc()
                PREDICTION_LOG_ROWS.labels("dropped").inc(len(part))
                log.warning("prediction log write failed: %s", exc)
        return written

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(self.flush_seconds)
            self._wake.clear()
            self.flush()

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        self._thread.join(timeout=10)
        self.flush()


# ---------------------------------------------------------------- reading side


def read_logs(sink, start: pd.Timestamp, end: pd.Timestamp,
              prefix: str = "predictions/") -> pd.DataFrame:
    """All logged rows with logged_at in [start, end). Only the day
    partitions in range are listed."""
    days = pd.date_range(start.normalize(), end.normalize(), freq="D")
    frames = []
    for day in days:
        for key in sink.list(f"{prefix}dt={day:%Y-%m-%d}/"):
            frames.append(pd.read_parquet(io.BytesIO(sink.read(key))))
    if not frames:
        return pd.DataFrame(columns=COLUMNS)
    df = pd.concat(frames, ignore_index=True)
    return df[(df["logged_at"] >= start) & (df["logged_at"] < end)].reset_index(drop=True)

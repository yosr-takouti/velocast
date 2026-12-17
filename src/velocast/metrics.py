"""Prometheus metrics for the API and the batch worker.

Each pod runs a single process (scaling happens with more pods, not more
workers per pod), so the default in-process registry is enough and no
multiprocess setup is needed.

Labels are kept low-cardinality on purpose: routes use the path template
(/batch/{job_id}, not the real id) and stations are never a label.
"""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0)

# ---------------------------------------------------------------- HTTP

HTTP_REQUESTS = Counter(
    "velocast_http_requests_total", "HTTP requests", ["method", "route", "status"]
)
HTTP_LATENCY = Histogram(
    "velocast_http_request_duration_seconds", "HTTP request latency", ["route"],
    buckets=LATENCY_BUCKETS,
)

# ---------------------------------------------------------------- model

PREDICTIONS = Counter(
    "velocast_predictions_total", "Rows predicted", ["source"]
)
INFERENCE_LATENCY = Histogram(
    "velocast_inference_duration_seconds", "Time spent in model.predict per call", ["source"],
    buckets=LATENCY_BUCKETS,
)
PREDICTED_VALUE = Histogram(
    "velocast_predicted_departures", "Distribution of predicted departures per station-hour",
    ["source"], buckets=(0.1, 0.25, 0.5, 1, 2, 3, 5, 8, 13, 21, 34),
)
INPUT_TEMPERATURE = Histogram(
    "velocast_input_temperature_celsius", "Temperature sent in prediction requests",
    buckets=(-20, -10, -5, 0, 5, 10, 15, 20, 25, 30, 35),
)
INPUT_PRECIPITATION = Histogram(
    "velocast_input_precipitation_mm", "Precipitation sent in prediction requests",
    buckets=(0, 0.1, 0.5, 1, 2, 5, 10, 20),
)
UNKNOWN_STATIONS = Counter(
    "velocast_unknown_station_rows_total",
    "Rows for stations the model never saw in training (new stations, typos)", ["source"],
)
MODEL_INFO = Gauge(
    "velocast_model_info", "Model currently served (value is always 1)", ["version", "source"]
)
MODEL_RELOADS = Counter("velocast_model_reloads_total", "Hot reloads of the champion model")

# ---------------------------------------------------------------- batch

BATCH_SUBMITTED = Counter("velocast_batch_jobs_submitted_total", "Batch jobs queued by the API")
BATCH_JOBS = Counter("velocast_batch_jobs_total", "Batch jobs handled by workers", ["outcome"])
BATCH_DURATION = Histogram(
    "velocast_batch_job_duration_seconds", "Worker time per batch job",
    buckets=(0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300),
)
BATCH_QUEUE_WAIT = Histogram(
    "velocast_batch_queue_wait_seconds", "Time a job waited in SQS before a worker took it",
    buckets=(1, 5, 15, 30, 60, 120, 300, 600, 1800),
)
BATCH_ROWS = Counter("velocast_batch_rows_total", "Rows predicted by batch workers")

# ---------------------------------------------------------------- prediction log

PREDICTION_LOG_ROWS = Counter(
    "velocast_prediction_log_rows_total", "Prediction log rows", ["outcome"]
)
PREDICTION_LOG_FLUSH_ERRORS = Counter(
    "velocast_prediction_log_flush_errors_total", "Failed writes of prediction log files"
)


def set_model_info(version: str, source: str) -> None:
    MODEL_INFO.clear()
    MODEL_INFO.labels(version=version, source=source).set(1)


def known_stations(pipeline) -> frozenset[str]:
    """Stations the target encoder saw during training."""
    try:
        encoder = pipeline.named_steps["preprocess"].named_transformers_["station"]
        return frozenset(str(s) for s in encoder.categories_[0])
    except (AttributeError, KeyError, IndexError):
        return frozenset()


def observe_predictions(source: str, inputs, preds, seconds: float, stations: frozenset) -> None:
    PREDICTIONS.labels(source).inc(len(preds))
    INFERENCE_LATENCY.labels(source).observe(seconds)
    for p in preds:
        PREDICTED_VALUE.labels(source).observe(float(p))
    if source == "online":
        for t in inputs["temperature"]:
            INPUT_TEMPERATURE.observe(float(t))
        for r in inputs["precipitation"]:
            INPUT_PRECIPITATION.observe(float(r))
    if stations:
        unknown = int((~inputs["station"].isin(stations)).sum())
        if unknown:
            UNKNOWN_STATIONS.labels(source).inc(unknown)

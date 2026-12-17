"""Batch prediction worker: consumes jobs from SQS, writes results to S3.

On EKS this runs as a Deployment that KEDA scales from 0 to N pods based on
the queue depth, so it costs nothing while the queue is empty.

Behaviour that matters in production:
  * long polling (20 s) so idle workers do not hammer SQS
  * SIGTERM finishes the current job before exiting, so a scale-in never
    drops work (the pod gets terminationGracePeriodSeconds to do so)
  * bad input is written to errors/<job_id>.json and removed from the queue;
    any other failure leaves the message for a retry and, after three
    attempts, the dead-letter queue
  * the champion model is re-checked between jobs, like the API does

Usage:
    velocast-worker
"""

from __future__ import annotations

import json
import logging
import os
import signal
import time
from pathlib import Path

from velocast import metrics
from velocast.batch import BatchConfig, clients, get_parquet, put_parquet
from velocast.config import Settings, get_settings
from velocast.model_store import LoadedModel, champion_version, load_model
from velocast.predict import run_model, to_output
from velocast.prediction_log import PredictionLogger

log = logging.getLogger("velocast.worker")
HEARTBEAT = Path(os.getenv("VELOCAST_HEARTBEAT_FILE", "/tmp/heartbeat"))


class Worker:
    def __init__(self, cfg: BatchConfig, settings: Settings, sqs, s3,
                 reload_seconds: float = 60, wait_seconds: int = 20,
                 visibility_timeout: int = 300):
        self.cfg, self.settings, self.sqs, self.s3 = cfg, settings, sqs, s3
        self.reload_seconds = reload_seconds
        self.wait_seconds = wait_seconds
        self.visibility_timeout = visibility_timeout
        self.model: LoadedModel = load_model(settings)
        self.stations = metrics.known_stations(self.model.pipeline)
        metrics.set_model_info(self.model.version, self.model.source)
        self.logger = PredictionLogger.from_env()
        self._last_check = time.monotonic()
        self.stopping = False
        self.processed = 0

    # ---------------------------------------------------------------- model

    def maybe_reload(self) -> None:
        if self.reload_seconds <= 0 or time.monotonic() - self._last_check < self.reload_seconds:
            return
        self._last_check = time.monotonic()
        try:
            latest = champion_version(self.settings)
        except Exception as exc:  # noqa: BLE001  keep the current model
            log.warning(json.dumps({"event": "reload_check_failed", "error": str(exc)}))
            return
        if latest and latest != self.model.version:
            old = self.model.version
            self.model = load_model(self.settings)
            self.stations = metrics.known_stations(self.model.pipeline)
            metrics.set_model_info(self.model.version, self.model.source)
            metrics.MODEL_RELOADS.inc()
            log.info(json.dumps({"event": "model_reloaded", "from_version": old,
                                 "to_version": self.model.version}))

    # ---------------------------------------------------------------- jobs

    def handle(self, message: dict) -> None:
        started = time.perf_counter()
        body = json.loads(message["Body"])
        job_id = body["job_id"]
        sent_ms = int(message.get("Attributes", {}).get("SentTimestamp", 0))
        queue_wait_s = round(time.time() - sent_ms / 1000, 2) if sent_ms else None
        if queue_wait_s is not None:
            metrics.BATCH_QUEUE_WAIT.observe(max(queue_wait_s, 0))

        try:
            rows = get_parquet(self.s3, self.cfg.bucket, body["input_key"])
            t0 = time.perf_counter()
            x, preds = run_model(self.model.pipeline, rows)
            metrics.observe_predictions("batch", x, preds, time.perf_counter() - t0,
                                        self.stations)
            result = to_output(x, preds)
        except (ValueError, KeyError, TypeError) as exc:
            # The input itself is wrong: retrying will not help.
            self.s3.put_object(
                Bucket=self.cfg.bucket, Key=self.cfg.key("errors", job_id),
                Body=json.dumps({"job_id": job_id, "error": str(exc)}).encode(),
            )
            self._delete(message)
            metrics.BATCH_JOBS.labels("rejected").inc()
            log.warning(json.dumps({"event": "job_rejected", "job_id": job_id,
                                    "error": str(exc)}))
            return

        result["model_version"] = self.model.version
        put_parquet(self.s3, self.cfg.bucket, self.cfg.key("results", job_id), result)
        self._delete(message)
        self.processed += 1
        if self.logger is not None:
            self.logger.log(x, preds, self.model.version, "batch", job_id)
        metrics.BATCH_JOBS.labels("done").inc()
        metrics.BATCH_ROWS.inc(len(result))
        metrics.BATCH_DURATION.observe(time.perf_counter() - started)
        log.info(json.dumps({
            "event": "job_done",
            "job_id": job_id,
            "rows": len(result),
            "model_version": self.model.version,
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
            "queue_wait_s": queue_wait_s,
        }))

    def _delete(self, message: dict) -> None:
        self.sqs.delete_message(QueueUrl=self.cfg.queue_url,
                                ReceiptHandle=message["ReceiptHandle"])

    def heartbeat(self) -> None:
        try:
            HEARTBEAT.touch()
        except OSError:
            pass

    def poll_once(self) -> int:
        self.heartbeat()
        resp = self.sqs.receive_message(
            QueueUrl=self.cfg.queue_url,
            MaxNumberOfMessages=1,
            WaitTimeSeconds=self.wait_seconds,
            VisibilityTimeout=self.visibility_timeout,
            MessageSystemAttributeNames=["SentTimestamp", "ApproximateReceiveCount"],
        )
        messages = resp.get("Messages", [])
        for m in messages:
            try:
                self.handle(m)
            except Exception as exc:  # noqa: BLE001  leave it for a retry / the DLQ
                metrics.BATCH_JOBS.labels("failed").inc()
                log.error(json.dumps({
                    "event": "job_failed",
                    "message_id": m.get("MessageId"),
                    "receive_count": m.get("Attributes", {}).get("ApproximateReceiveCount"),
                    "error": repr(exc),
                }))
        if messages:
            self.heartbeat()
        return len(messages)

    def run(self) -> None:
        log.info(json.dumps({"event": "worker_started", "model_version": self.model.version,
                             "queue": self.cfg.queue_url}))
        while not self.stopping:
            self.maybe_reload()
            self.poll_once()
        if self.logger is not None:
            self.logger.close()
        log.info(json.dumps({"event": "worker_stopped", "processed": self.processed}))

    def request_stop(self, *_):
        log.info(json.dumps({"event": "stop_requested"}))
        self.stopping = True


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    cfg = BatchConfig.from_env()
    if cfg is None:
        raise SystemExit("VELOCAST_QUEUE_URL and VELOCAST_BATCH_BUCKET must be set")
    sqs, s3 = clients(cfg)
    from prometheus_client import start_http_server

    start_http_server(int(os.getenv("VELOCAST_METRICS_PORT", "9100")))
    worker = Worker(cfg, get_settings(), sqs, s3,
                    reload_seconds=float(os.getenv("VELOCAST_RELOAD_SECONDS", "60")))
    signal.signal(signal.SIGTERM, worker.request_stop)
    signal.signal(signal.SIGINT, worker.request_stop)
    worker.run()


if __name__ == "__main__":
    main()

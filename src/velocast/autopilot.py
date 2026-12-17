"""Autopilot: turns monitoring alerts into actions.

Alertmanager posts alerts here (webhook receiver). Two alerts are acted on:

  VelocastFeatureDrift      the inputs moved away from the training data
                            -> start a retrain job right away
  VelocastAccuracyDegraded  live RMSE is over 1.3x the holdout RMSE
                            -> put @previous back as @champion (the API and
                               workers pick it up within a minute), then
                               start a retrain job

Guard rails, because an automation that loops is worse than none:
  * one automatic retrain per VELOCAST_RETRAIN_COOLDOWN_HOURS (default 24)
  * one automatic rollback per VELOCAST_ROLLBACK_COOLDOWN_HOURS (default 24),
    so two bad models can never be swapped back and forth
  * no rollback if the champion was promoted more than
    VELOCAST_ROLLBACK_MAX_AGE_DAYS ago (default 14): the previous model is
    then older still, and a retrain is the better answer
  * VELOCAST_AUTOPILOT_DRY_RUN=true logs what would happen and does nothing
  * new versions from a retrain still wait for the approval workflow

Every decision is logged, counted in Prometheus and sent to
VELOCAST_WEBHOOK_URL (Slack or Teams) when set.

Run:
    uvicorn velocast.autopilot:app --port 8080
"""

from __future__ import annotations

import json
import logging
import os
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta

import requests
from fastapi import FastAPI, Header, HTTPException, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, generate_latest

log = logging.getLogger("velocast.autopilot")

ACTIONS = Counter("velocast_autopilot_actions_total", "Autopilot decisions",
                  ["action", "outcome"])

AUTO_LABEL = "velocast.io/trigger"


@dataclass
class Config:
    namespace: str = field(default_factory=lambda: os.getenv("POD_NAMESPACE", "velocast"))
    retrain_cronjob: str = field(
        default_factory=lambda: os.getenv("VELOCAST_RETRAIN_CRONJOB", "velocast-retrain"))
    retrain_cooldown: timedelta = field(default_factory=lambda: timedelta(
        hours=float(os.getenv("VELOCAST_RETRAIN_COOLDOWN_HOURS", "24"))))
    rollback_cooldown: timedelta = field(default_factory=lambda: timedelta(
        hours=float(os.getenv("VELOCAST_ROLLBACK_COOLDOWN_HOURS", "24"))))
    rollback_max_age: timedelta = field(default_factory=lambda: timedelta(
        days=float(os.getenv("VELOCAST_ROLLBACK_MAX_AGE_DAYS", "14"))))
    rollback_enabled: bool = field(default_factory=lambda: os.getenv(
        "VELOCAST_AUTOPILOT_ROLLBACK", "true").lower() == "true")
    dry_run: bool = field(default_factory=lambda: os.getenv(
        "VELOCAST_AUTOPILOT_DRY_RUN", "false").lower() == "true")
    token: str | None = field(default_factory=lambda: os.getenv("VELOCAST_AUTOPILOT_TOKEN"))
    webhook: str | None = field(default_factory=lambda: os.getenv("VELOCAST_WEBHOOK_URL"))


@dataclass
class Decision:
    alert: str
    action: str
    outcome: str  # done, skipped, dry_run, failed
    detail: str
    at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())


# ---------------------------------------------------------------- retrain


def _batch_api():
    from kubernetes import client, config

    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()
    return client.BatchV1Api()


def trigger_retrain(cfg: Config, batch, reason: str, now: datetime | None = None) -> Decision:
    """Create a Job from the retrain CronJob, unless one was started by the
    autopilot within the cooldown."""
    now = now or datetime.now(UTC)
    recent = batch.list_namespaced_job(cfg.namespace, label_selector=f"{AUTO_LABEL}=autopilot")
    for job in recent.items:
        created = job.metadata.creation_timestamp
        if created and now - created < cfg.retrain_cooldown:
            return Decision(reason, "retrain", "skipped",
                            f"{job.metadata.name} already started at {created.isoformat()}")

    if cfg.dry_run:
        return Decision(reason, "retrain", "dry_run", "would create a retrain job")

    name = job_from_cronjob(batch, cfg.namespace, cfg.retrain_cronjob, "autopilot", reason, now)
    return Decision(reason, "retrain", "done", f"created job {name}")


def job_from_cronjob(batch, namespace: str, cronjob: str, trigger: str, reason: str,
                     now: datetime | None = None) -> str:
    """Start a one-off Job from a CronJob's template, like
    `kubectl create job --from=cronjob/...`. Returns the Job name."""
    from kubernetes import client

    now = now or datetime.now(UTC)
    cron = batch.read_namespaced_cron_job(cronjob, namespace)
    name = f"{cronjob}-{trigger}-{now:%Y%m%d%H%M}"[:63]
    job = client.V1Job(
        metadata=client.V1ObjectMeta(
            name=name,
            namespace=namespace,
            labels={AUTO_LABEL: trigger},
            annotations={"velocast.io/reason": reason[:250]},
        ),
        spec=cron.spec.job_template.spec,
    )
    batch.create_namespaced_job(namespace, job)
    return name


# ---------------------------------------------------------------- rollback


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def auto_rollback(cfg: Config, mlflow_client, model_name: str, reason: str,
                  now: datetime | None = None) -> Decision:
    from mlflow.exceptions import MlflowException

    from velocast.registry import PREVIOUS, rollback

    now = now or datetime.now(UTC)
    if not cfg.rollback_enabled:
        return Decision(reason, "rollback", "skipped", "automatic rollback is disabled")

    model = mlflow_client.get_registered_model(model_name)
    last = _parse(model.tags.get("autopilot_last_rollback"))
    if last and now - last < cfg.rollback_cooldown:
        return Decision(reason, "rollback", "skipped",
                        f"already rolled back at {last.isoformat()}; waiting for a human")

    try:
        champion = mlflow_client.get_model_version_by_alias(model_name, "champion")
        previous = mlflow_client.get_model_version_by_alias(model_name, PREVIOUS)
    except MlflowException:
        return Decision(reason, "rollback", "skipped", "no @previous version to restore")

    promoted = _parse(champion.tags.get("promoted_at"))
    if promoted is None or now - promoted > cfg.rollback_max_age:
        return Decision(reason, "rollback", "skipped",
                        f"champion v{champion.version} has served for longer than "
                        f"{cfg.rollback_max_age.days} days; v{previous.version} is not a "
                        "better bet than a retrain")

    if cfg.dry_run:
        return Decision(reason, "rollback", "dry_run",
                        f"would restore v{previous.version} over v{champion.version}")

    rollback(mlflow_client, model_name, actor="velocast-autopilot")
    mlflow_client.set_registered_model_tag(model_name, "autopilot_last_rollback", now.isoformat())
    return Decision(reason, "rollback", "done",
                    f"restored v{previous.version}, v{champion.version} is now @previous")


# ---------------------------------------------------------------- handling


class Autopilot:
    def __init__(self, cfg: Config | None = None, batch=None, mlflow_client=None,
                 model_name: str | None = None):
        self.cfg = cfg or Config()
        self._batch = batch
        self._mlflow = mlflow_client
        self.model_name = model_name or os.getenv("VELOCAST_MODEL_NAME", "velocast-demand")
        self.history: deque[Decision] = deque(maxlen=100)

    @property
    def batch(self):
        if self._batch is None:
            self._batch = _batch_api()
        return self._batch

    @property
    def mlflow(self):
        if self._mlflow is None:
            import mlflow
            from mlflow import MlflowClient

            uri = os.getenv("MLFLOW_TRACKING_URI")
            if uri:
                mlflow.set_tracking_uri(uri)
            self._mlflow = MlflowClient()
        return self._mlflow

    def handle(self, alert: dict) -> list[Decision]:
        name = alert.get("labels", {}).get("alertname", "")
        if alert.get("status") != "firing":
            return []
        detail = alert.get("annotations", {}).get("summary", name)
        reason = f"{name}: {detail}"
        decisions: list[Decision] = []
        try:
            if name == "VelocastAccuracyDegraded":
                decisions.append(auto_rollback(self.cfg, self.mlflow, self.model_name, reason))
                decisions.append(trigger_retrain(self.cfg, self.batch, reason))
            elif name == "VelocastFeatureDrift":
                decisions.append(trigger_retrain(self.cfg, self.batch, reason))
        except Exception as exc:  # noqa: BLE001  report, never crash the receiver
            decisions.append(Decision(reason, "error", "failed", repr(exc)))
        for d in decisions:
            self._record(d)
        return decisions

    def _record(self, d: Decision) -> None:
        self.history.append(d)
        ACTIONS.labels(d.action, d.outcome).inc()
        log.info(json.dumps({"event": "autopilot_decision", **asdict(d)}))
        if self.cfg.webhook and d.outcome in {"done", "failed", "dry_run"}:
            text = f"VeloCast autopilot, {d.action} {d.outcome}: {d.detail} ({d.alert})"
            try:
                requests.post(self.cfg.webhook, json={"text": text}, timeout=10)
            except requests.RequestException as exc:
                log.warning("notification failed: %s", exc)


# ---------------------------------------------------------------- web app

logging.basicConfig(level=logging.INFO, format="%(message)s")
pilot = Autopilot()
app = FastAPI(title="VeloCast autopilot")


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "dry_run": pilot.cfg.dry_run}


@app.get("/history")
def history() -> list[dict]:
    return [asdict(d) for d in reversed(pilot.history)]


@app.get("/metrics", include_in_schema=False)
def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/alertmanager")
def alertmanager(payload: dict, authorization: str | None = Header(default=None)) -> dict:
    if pilot.cfg.token and authorization != f"Bearer {pilot.cfg.token}":
        raise HTTPException(status_code=401, detail="bad token")
    decisions = []
    for alert in payload.get("alerts", []):
        decisions += pilot.handle(alert)
    return {"decisions": [asdict(d) for d in decisions]}

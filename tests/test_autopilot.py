from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from velocast.autopilot import Autopilot, Config, auto_rollback, trigger_retrain

NOW = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)


class FakeBatch:
    """Just enough of kubernetes.client.BatchV1Api."""

    def __init__(self):
        self.jobs = []

    def list_namespaced_job(self, namespace, label_selector=""):
        return SimpleNamespace(items=self.jobs)

    def read_namespaced_cron_job(self, name, namespace):
        from kubernetes import client

        spec = client.V1JobSpec(template=client.V1PodTemplateSpec(
            spec=client.V1PodSpec(containers=[client.V1Container(name="retrain", image="x")])))
        return SimpleNamespace(spec=SimpleNamespace(job_template=SimpleNamespace(spec=spec)))

    def create_namespaced_job(self, namespace, job):
        job.metadata.creation_timestamp = NOW
        self.jobs.append(job)
        return job


def alert(name, status="firing"):
    return {"status": status, "labels": {"alertname": name},
            "annotations": {"summary": f"{name} test"}}


def cfg(**overrides):
    c = Config(namespace="velocast", retrain_cronjob="velocast-retrain",
               retrain_cooldown=timedelta(hours=24), rollback_cooldown=timedelta(hours=24),
               rollback_max_age=timedelta(days=14), rollback_enabled=True, dry_run=False,
               token=None, webhook=None)
    for k, v in overrides.items():
        setattr(c, k, v)
    return c


# ---------------------------------------------------------------- retrain


def test_retrain_creates_a_job_then_respects_the_cooldown():
    batch = FakeBatch()
    first = trigger_retrain(cfg(), batch, "drift", now=NOW)
    assert first.outcome == "done" and len(batch.jobs) == 1
    assert batch.jobs[0].metadata.labels["velocast.io/trigger"] == "autopilot"

    second = trigger_retrain(cfg(), batch, "drift again", now=NOW + timedelta(hours=3))
    assert second.outcome == "skipped" and len(batch.jobs) == 1

    later = trigger_retrain(cfg(), batch, "drift tomorrow", now=NOW + timedelta(hours=25))
    assert later.outcome == "done" and len(batch.jobs) == 2


def test_dry_run_creates_nothing():
    batch = FakeBatch()
    assert trigger_retrain(cfg(dry_run=True), batch, "drift", now=NOW).outcome == "dry_run"
    assert batch.jobs == []


# ---------------------------------------------------------------- rollback


@pytest.fixture
def registry(trained_env):
    """Champion v_new promoted recently over v_old; restores state afterwards."""
    import mlflow
    from mlflow import MlflowClient

    from velocast.registry import promote

    mlflow.set_tracking_uri(trained_env["MLFLOW_TRACKING_URI"])
    client = MlflowClient()
    name = "velocast-demand"
    original = client.get_model_version_by_alias(name, "champion")
    new = client.create_model_version(name, source=original.source, run_id=original.run_id)
    promote(client, name, str(new.version), actor="test")
    client.set_model_version_tag(name, new.version, "promoted_at", NOW.isoformat())
    yield client, name, str(original.version), str(new.version)
    client.set_registered_model_alias(name, "champion", original.version)
    client.delete_registered_model_tag(name, "autopilot_last_rollback")


def test_rollback_restores_previous_once(registry):
    client, name, old, new = registry
    d = auto_rollback(cfg(), client, name, "accuracy", now=NOW + timedelta(days=2))
    assert d.outcome == "done", d.detail
    assert str(client.get_model_version_by_alias(name, "champion").version) == old

    again = auto_rollback(cfg(), client, name, "accuracy", now=NOW + timedelta(days=2, hours=1))
    assert again.outcome == "skipped"
    assert "waiting for a human" in again.detail
    assert str(client.get_model_version_by_alias(name, "champion").version) == old


def test_no_rollback_for_a_long_serving_champion(registry):
    client, name, _, new = registry
    d = auto_rollback(cfg(), client, name, "accuracy", now=NOW + timedelta(days=30))
    assert d.outcome == "skipped"
    assert str(client.get_model_version_by_alias(name, "champion").version) == new


def test_rollback_dry_run_and_disabled(registry):
    client, name, _, new = registry
    assert auto_rollback(cfg(dry_run=True), client, name, "a", now=NOW).outcome == "dry_run"
    assert auto_rollback(cfg(rollback_enabled=False), client, name, "a",
                         now=NOW).outcome == "skipped"
    assert str(client.get_model_version_by_alias(name, "champion").version) == new


# ---------------------------------------------------------------- receiver


def test_accuracy_alert_rolls_back_and_retrains(registry, monkeypatch):
    client, name, old, _ = registry
    import velocast.autopilot as ap

    real = ap.auto_rollback
    monkeypatch.setattr(ap, "auto_rollback",
                        lambda c, m, n, r: real(c, m, n, r, now=NOW + timedelta(hours=1)))
    batch = FakeBatch()
    pilot = Autopilot(cfg(), batch=batch, mlflow_client=client, model_name=name)
    decisions = pilot.handle(alert("VelocastAccuracyDegraded"))
    assert [d.action for d in decisions] == ["rollback", "retrain"]
    assert all(d.outcome == "done" for d in decisions), decisions
    assert str(client.get_model_version_by_alias(name, "champion").version) == old


def test_resolved_and_unrelated_alerts_are_ignored():
    pilot = Autopilot(cfg(), batch=FakeBatch(), mlflow_client=object())
    assert pilot.handle(alert("VelocastFeatureDrift", status="resolved")) == []
    assert pilot.handle(alert("VelocastApiDown")) == []


def test_errors_are_reported_not_raised():
    class Broken(FakeBatch):
        def list_namespaced_job(self, *a, **k):
            raise RuntimeError("API server unreachable")

    pilot = Autopilot(cfg(), batch=Broken(), mlflow_client=object())
    [d] = pilot.handle(alert("VelocastFeatureDrift"))
    assert d.outcome == "failed" and "unreachable" in d.detail


def test_webhook_endpoint_and_token(monkeypatch):
    from fastapi.testclient import TestClient

    import velocast.autopilot as ap

    batch = FakeBatch()
    monkeypatch.setattr(ap, "pilot", Autopilot(cfg(token="s3cret"), batch=batch,
                                               mlflow_client=object()))
    client = TestClient(ap.app)
    body = {"alerts": [alert("VelocastFeatureDrift")]}
    assert client.post("/alertmanager", json=body).status_code == 401
    r = client.post("/alertmanager", json=body, headers={"Authorization": "Bearer s3cret"})
    assert r.status_code == 200
    assert r.json()["decisions"][0]["outcome"] == "done"
    assert client.get("/history").json()[0]["action"] == "retrain"
    assert "velocast_autopilot_actions_total" in client.get("/metrics").text

import json

import pandas as pd
import pytest

moto = pytest.importorskip("moto")

REGION = "ca-central-1"
BUCKET = "velocast-test-data"


@pytest.fixture
def aws(trained_env, monkeypatch):
    import boto3

    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setenv("AWS_REGION", REGION)
    with moto.mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        sqs = boto3.client("sqs", region_name=REGION)
        s3.create_bucket(Bucket=BUCKET,
                         CreateBucketConfiguration={"LocationConstraint": REGION})
        queue_url = sqs.create_queue(QueueName="velocast-batch")["QueueUrl"]
        monkeypatch.setenv("VELOCAST_QUEUE_URL", queue_url)
        monkeypatch.setenv("VELOCAST_BATCH_BUCKET", BUCKET)
        yield sqs, s3


def rows(n=3, **overrides):
    base = {"station": "Station 001 (Plateau-Mont-Royal)", "hour": "2024-07-10T17:00:00",
            "temperature": 24.0, "precipitation": 0.0, "wind_speed": 10.0}
    return [{**base, **overrides} for _ in range(n)]


def make_worker(sqs, s3):
    from velocast.batch import BatchConfig
    from velocast.config import get_settings
    from velocast.worker import Worker

    return Worker(BatchConfig.from_env(), get_settings(), sqs, s3,
                  reload_seconds=0, wait_seconds=0, visibility_timeout=1)


def test_job_round_trip_through_api_queue_and_worker(aws):
    from fastapi.testclient import TestClient

    from service.app import app, batch_state

    sqs, s3 = aws
    batch_state.clear()
    with TestClient(app) as client:
        r = client.post("/batch", json={"items": rows(250)})
        assert r.status_code == 202
        job_id = r.json()["job_id"]
        assert client.get(f"/batch/{job_id}").json()["status"] == "pending"

        worker = make_worker(sqs, s3)
        assert worker.poll_once() == 1

        done = client.get(f"/batch/{job_id}").json()
        assert done["status"] == "done"
        assert done["download_url"].startswith("https://")

    key = done["result_uri"].split(f"{BUCKET}/", 1)[1]
    result = pd.read_parquet(__import__("io").BytesIO(
        s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()))
    assert len(result) == 250
    assert (result["expected_departures"] >= 0).all()
    assert result["model_version"].nunique() == 1

    attrs = sqs.get_queue_attributes(QueueUrl=worker.cfg.queue_url,
                                     AttributeNames=["ApproximateNumberOfMessages"])
    assert attrs["Attributes"]["ApproximateNumberOfMessages"] == "0"
    batch_state.clear()


def test_bad_input_is_reported_and_removed_from_the_queue(aws):
    from velocast.batch import BatchConfig, status, submit

    sqs, s3 = aws
    cfg = BatchConfig.from_env()
    bad = pd.DataFrame(rows(2)).drop(columns=["temperature"])
    job_id = submit(cfg, sqs, s3, bad)

    make_worker(sqs, s3).poll_once()
    st = status(cfg, s3, job_id)
    assert st["status"] == "failed"
    assert "temperature" in st["error"]


def test_transient_failure_leaves_the_message_for_retry(aws, monkeypatch):
    from velocast.batch import BatchConfig, submit

    sqs, s3 = aws
    cfg = BatchConfig.from_env()
    submit(cfg, sqs, s3, pd.DataFrame(rows(2)))
    worker = make_worker(sqs, s3)

    def boom(*_args, **_kw):
        raise ConnectionError("S3 is having a bad day")

    monkeypatch.setattr("velocast.worker.put_parquet", boom)
    worker.poll_once()
    attrs = sqs.get_queue_attributes(
        QueueUrl=cfg.queue_url,
        AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"],
    )["Attributes"]
    in_queue = int(attrs["ApproximateNumberOfMessages"]) + int(
        attrs["ApproximateNumberOfMessagesNotVisible"])
    assert in_queue == 1  # not deleted: SQS will redeliver it, then the DLQ takes over


def test_sigterm_stops_after_the_current_job(aws):
    sqs, s3 = aws
    worker = make_worker(sqs, s3)
    worker.request_stop()
    worker.run()  # returns immediately instead of polling forever
    assert worker.stopping


def test_batch_endpoints_return_503_without_a_queue(trained_env, monkeypatch):
    from fastapi.testclient import TestClient

    from service.app import app, batch_state

    monkeypatch.delenv("VELOCAST_QUEUE_URL", raising=False)
    batch_state.clear()
    with TestClient(app) as client:
        assert client.post("/batch", json={"items": rows(1)}).status_code == 503


def test_message_body_is_small(aws):
    from velocast.batch import BatchConfig, submit

    sqs, s3 = aws
    cfg = BatchConfig.from_env()
    submit(cfg, sqs, s3, pd.DataFrame(rows(20_000)))
    msg = sqs.receive_message(QueueUrl=cfg.queue_url)["Messages"][0]
    assert len(msg["Body"]) < 1_000
    assert json.loads(msg["Body"])["rows"] == 20_000

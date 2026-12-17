import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from velocast.monitoring import build_reference, drift, live_accuracy, psi, run
from velocast.prediction_log import LocalSink, PredictionLogger, read_logs


@pytest.fixture(scope="module")
def data(sample_data_dir) -> pd.DataFrame:
    return pd.read_parquet(sample_data_dir / "processed" / "hourly_station_demand.parquet")


@pytest.fixture(scope="module")
def model(trained_env):
    import joblib

    return joblib.load(trained_env["VELOCAST_LOCAL_MODEL"])


@pytest.fixture(scope="module")
def reference(trained_env) -> dict:
    path = Path(trained_env["VELOCAST_LOCAL_MODEL"]).with_name("reference_profile.json")
    return json.loads(path.read_text())


def as_logs(df: pd.DataFrame, model) -> pd.DataFrame:
    from velocast.features import RAW_COLUMNS

    out = df[RAW_COLUMNS].copy()
    out["expected_departures"] = np.clip(model.predict(out), 0, None)
    out["model_version"] = "1"
    return out


def test_psi_basics():
    assert psi([0.5, 0.5], [0.5, 0.5]) == pytest.approx(0, abs=1e-9)
    assert psi([0.5, 0.5], [0.9, 0.1]) > 0.25


def test_reference_is_saved_with_the_model(reference):
    assert set(reference["numeric"]) == {"temperature", "precipitation", "wind_speed"}
    assert len(reference["hour_of_day"]) == 24
    assert reference["holdout_rmse"] > 0
    assert sum(reference["numeric"]["temperature"]["props"]) == pytest.approx(1)


def test_no_drift_on_data_like_training(data, model):
    train = data[data["hour"] < data["hour"].max() - pd.Timedelta(weeks=2)]
    from velocast.features import RAW_COLUMNS

    ref_rows = train.sample(5_000, random_state=0)
    ref = build_reference(train, np.clip(model.predict(ref_rows[RAW_COLUMNS]), 0, None), 1.0)
    sample = train.sample(min(len(train), 10_000), random_state=1)
    result = drift(as_logs(sample, model), ref)
    assert all(v["status"] == "ok" for v in result.values()), result


def test_cold_snap_is_flagged(data, model, reference):
    cold = data.sample(10_000, random_state=2).assign(
        temperature=lambda d: d["temperature"] - 18
    )
    result = drift(as_logs(cold, model), reference)
    assert result["temperature"]["status"] == "alert"
    # The model reacts to the cold, so the prediction distribution moves too.
    assert result["prediction"]["psi"] > 0.05


def test_night_only_traffic_shifts_hour_mix(data, model, reference):
    nights = data[data["hour"].dt.hour < 5]
    assert drift(as_logs(nights, model), reference)["hour_of_day"]["status"] == "alert"


def test_live_accuracy_matches_holdout_on_known_data(data, model, reference):
    recent = data[data["hour"] > data["hour"].max() - pd.Timedelta(weeks=2)]
    acc = live_accuracy(as_logs(recent, model), data, reference["holdout_rmse"])
    assert acc["matched_rows"] == len(recent)
    assert acc["rmse_ratio_vs_holdout"] < 1.3


def test_live_accuracy_degrades_when_the_world_changes(data, model, reference):
    recent = data[data["hour"] > data["hour"].max() - pd.Timedelta(weeks=2)]
    busier = data.assign(departures=data["departures"] * 3)  # e.g. a new bike lane
    acc = live_accuracy(as_logs(recent, model), busier, reference["holdout_rmse"])
    assert acc["status"] == "alert"
    assert acc["bias"] < 0  # under-predicting


def test_logger_partitions_and_reads_back(tmp_path, data, model):
    sink = LocalSink(tmp_path)
    logger = PredictionLogger(sink, flush_rows=1_000_000, flush_seconds=3600)
    rows = as_logs(data.head(300), model)
    logger.log(rows, rows["expected_departures"], "7", "online", "req-1")
    logger.close()

    files = sink.list("predictions/")
    assert files and all("/dt=" in f and "/hour=" in f for f in files)
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    back = read_logs(sink, now - pd.Timedelta(hours=1), now + pd.Timedelta(hours=1))
    assert len(back) == 300
    assert set(back["model_version"]) == {"7"}


def test_logger_drops_instead_of_growing_forever(tmp_path, data, model):
    logger = PredictionLogger(LocalSink(tmp_path), flush_rows=10**9, flush_seconds=3600,
                              max_buffer_rows=100)
    rows = as_logs(data.head(80), model)
    logger.log(rows, rows["expected_departures"], "1", "online")
    logger.log(rows, rows["expected_departures"], "1", "online")  # over the cap: dropped
    assert logger.flush() == 80


def test_logger_works_with_s3(tmp_path, data, model, monkeypatch):
    moto = pytest.importorskip("moto")
    import boto3

    from velocast.prediction_log import S3Sink

    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ca-central-1")
    with moto.mock_aws():
        s3 = boto3.client("s3", region_name="ca-central-1")
        s3.create_bucket(Bucket="velocast-logs-test",
                         CreateBucketConfiguration={"LocationConstraint": "ca-central-1"})
        sink = S3Sink("velocast-logs-test", client=s3)
        logger = PredictionLogger(sink, flush_seconds=3600)
        rows = as_logs(data.head(50), model)
        logger.log(rows, rows["expected_departures"], "1", "batch", "job-1")
        logger.close()
        now = pd.Timestamp.now(tz="UTC").tz_localize(None)
        assert len(read_logs(sink, now - pd.Timedelta(hours=1), now + pd.Timedelta(hours=1))) == 50


def test_report_and_pushgateway(data, model, reference, monkeypatch):
    from velocast import monitoring

    pushed = {}
    monkeypatch.setattr("prometheus_client.push_to_gateway",
                        lambda gw, job, registry: pushed.update(gw=gw, job=job, reg=registry))
    logs = as_logs(data.sample(5_000, random_state=4), model)
    now = pd.Timestamp.now()
    report = run(logs, reference, now - pd.Timedelta(days=7), now, actuals=data)
    assert report.status in {"ok", "warn", "alert"}
    assert "PSI" in report.markdown()

    monitoring.push_metrics(report, "http://pushgateway:9091")
    names = {m.name for m in pushed["reg"].collect()}
    assert {"velocast_drift_psi", "velocast_live_rmse_ratio"} <= names

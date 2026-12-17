import pytest
from fastapi.testclient import TestClient


@pytest.fixture(scope="module")
def client(trained_env):
    from service.app import app

    with TestClient(app) as c:
        yield c


def item(**overrides):
    base = {
        "station": "Station 001 (Plateau-Mont-Royal)",
        "hour": "2024-07-10T17:00:00",
        "temperature": 24.0,
        "precipitation": 0.0,
        "wind_speed": 10.0,
    }
    return {**base, **overrides}


def test_health_and_ready(client):
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/ready").status_code == 200
    assert client.get("/model").json()["source"] == "mlflow"


def test_predict_returns_non_negative_counts(client):
    r = client.post("/predict", json={"items": [item(), item(hour="2024-07-10T03:00:00")]})
    assert r.status_code == 200
    preds = [p["expected_departures"] for p in r.json()["predictions"]]
    assert all(p >= 0 for p in preds)
    assert preds[0] > preds[1]  # rush hour busier than 3 a.m.
    assert "x-request-id" in r.headers


def test_rain_lowers_demand(client):
    dry, wet = client.post(
        "/predict", json={"items": [item(), item(precipitation=6.0)]}
    ).json()["predictions"]
    assert wet["expected_departures"] < dry["expected_departures"]


def test_timezone_offsets_are_converted(client):
    # 21:00 UTC is 17:00 in Montréal in July
    r = client.post("/predict", json={"items": [item(hour="2024-07-10T21:00:00Z")]})
    assert r.json()["predictions"][0]["hour"].startswith("2024-07-10T17:00")


def test_unknown_station_still_gets_a_prediction(client):
    r = client.post("/predict", json={"items": [item(station="Brand new station")]})
    assert r.status_code == 200


def test_validation_errors(client):
    assert client.post("/predict", json={"items": []}).status_code == 422
    assert client.post("/predict", json={"items": [item(temperature=90)]}).status_code == 422
    assert client.post("/predict", json={"items": [item(precipitation=-1)]}).status_code == 422


def test_hot_reload_follows_the_champion_alias(client, trained_env):
    import mlflow
    from mlflow import MlflowClient

    from service.app import refresh_model

    mlflow.set_tracking_uri(trained_env["MLFLOW_TRACKING_URI"])
    mc = MlflowClient()
    name = "velocast-demand"
    original = mc.get_model_version_by_alias(name, "champion")
    new = mc.create_model_version(name, source=original.source, run_id=original.run_id)

    assert refresh_model() is False  # nothing changed yet
    mc.set_registered_model_alias(name, "champion", new.version)
    assert refresh_model() is True
    assert client.get("/model").json()["version"] == str(new.version)
    assert client.post("/predict", json={"items": [item()]}).status_code == 200

    mc.set_registered_model_alias(name, "champion", original.version)
    assert refresh_model() is True
    assert client.get("/model").json()["version"] == str(original.version)


def test_metrics_endpoint(client):
    client.post("/predict", json={"items": [item(), item(station="Never seen before")]})
    client.get("/batch/abc123")  # 503 without a queue: still counted, by route template
    body = client.get("/metrics").text
    assert 'velocast_predictions_total{source="online"}' in body
    assert "velocast_unknown_station_rows_total" in body
    assert 'route="/batch/{job_id}"' in body
    assert "abc123" not in body  # ids never become labels
    assert "velocast_model_info{" in body

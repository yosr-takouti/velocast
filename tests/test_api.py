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

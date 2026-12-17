import os

import pytest

pytest.importorskip("prefect")

from prefect.testing.utilities import prefect_test_harness  # noqa: E402


@pytest.fixture(scope="module")
def prefect_env():
    with prefect_test_harness():
        yield


def test_flow_trains_and_registers_a_challenger(trained_env, prefect_env, monkeypatch, tmp_path):
    from velocast.pipeline import retrain

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("VELOCAST_PROMOTION_MODE", "manual")
    result = retrain(
        skip_ingest=True,
        holdout_weeks=2,
        params={"learning_rate": 0.1, "max_iter": 40, "max_leaf_nodes": 15},
    )
    # A champion already exists, so in manual mode the new version must not
    # take over on its own.
    assert result["promoted"] is False
    assert result["decision"] in {"rejected by gate", "waiting for approval (gate passed)"}


def test_flow_stops_on_bad_data(trained_env, prefect_env, monkeypatch, tmp_path):
    import pandas as pd

    from velocast.pipeline import retrain
    from velocast.validate import DataValidationError

    bad_dir = tmp_path / "data"
    (bad_dir / "processed").mkdir(parents=True)
    src = os.path.join(trained_env["VELOCAST_DATA_DIR"], "processed",
                       "hourly_station_demand.parquet")
    pd.read_parquet(src).assign(departures=-1).to_parquet(
        bad_dir / "processed" / "hourly_station_demand.parquet"
    )
    monkeypatch.setenv("VELOCAST_DATA_DIR", str(bad_dir))
    with pytest.raises(DataValidationError):
        retrain(skip_ingest=True, holdout_weeks=2)

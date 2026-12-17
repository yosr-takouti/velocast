import json
from pathlib import Path

import pandas as pd

from velocast.features import add_time_features
from velocast.train import time_split


def test_time_features():
    df = pd.DataFrame({
        "hour": pd.to_datetime(["2024-06-24 17:00", "2024-06-29 03:00"]),
        "precipitation": [0.0, 2.0],
    })
    out = add_time_features(df)
    assert out["is_holiday"].tolist() == [1, 0]  # 24 June: Fête nationale du Québec
    assert out["is_weekend"].tolist() == [0, 1]
    assert out["is_raining"].tolist() == [0, 1]
    assert out["hour_of_day"].tolist() == [17, 3]


def test_time_split_has_no_overlap():
    df = pd.DataFrame({"hour": pd.date_range("2024-05-01", periods=24 * 60, freq="h")})
    train, test = time_split(df, holdout_weeks=2)
    assert train["hour"].max() < test["hour"].min()


def test_training_beats_baseline_and_is_promoted(trained_env):
    meta = json.loads(Path(trained_env["VELOCAST_LOCAL_MODEL"]).with_suffix(".json").read_text())
    assert meta["promoted"] is True
    assert meta["holdout"]["rmse"] < meta["baseline"]["rmse"]

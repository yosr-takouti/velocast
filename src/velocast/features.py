"""Feature engineering and the model pipeline.

Everything from raw inputs to the prediction lives inside one scikit-learn
Pipeline. The API therefore sends the same raw fields it receives
(station, hour, weather) and there is no second copy of the feature logic in
the service that could drift away from training.
"""

from __future__ import annotations

from functools import lru_cache

import holidays
import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.model_selection import KFold
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import FunctionTransformer, TargetEncoder

RAW_COLUMNS = ["station", "hour", "temperature", "precipitation", "wind_speed"]
TARGET = "departures"

# Types MLflow's skops serializer must be told to trust when saving this
# pipeline. Both are ours or scikit-learn's, so they are safe to load.
SKOPS_TRUSTED_TYPES = [
    "sklearn.ensemble._hist_gradient_boosting.predictor.TreePredictor",
    "velocast.features.add_time_features",
    "sklearn.model_selection._split.KFold",
]

NUMERIC_FEATURES = [
    "hour_of_day", "day_of_week", "month", "is_weekend", "is_holiday",
    "hour_sin", "hour_cos", "temperature", "precipitation", "is_raining", "wind_speed",
]


@lru_cache(maxsize=16)
def _quebec_holidays(year: int) -> frozenset:
    return frozenset(holidays.country_holidays("CA", subdiv="QC", years=year).keys())


def add_time_features(df: pd.DataFrame) -> pd.DataFrame:
    """Calendar and weather features derived from the raw columns."""
    out = df.copy()
    ts = pd.to_datetime(out["hour"])
    out["hour_of_day"] = ts.dt.hour
    out["day_of_week"] = ts.dt.dayofweek
    out["month"] = ts.dt.month
    out["is_weekend"] = (out["day_of_week"] >= 5).astype("int8")
    dates = ts.dt.date
    flags = {d: int(d in _quebec_holidays(d.year)) for d in dates.unique()}
    out["is_holiday"] = dates.map(flags).astype("int8")
    angle = 2 * np.pi * out["hour_of_day"] / 24
    out["hour_sin"] = np.sin(angle)
    out["hour_cos"] = np.cos(angle)
    out["is_raining"] = (out["precipitation"] > 0.1).astype("int8")
    return out


def build_pipeline(
    learning_rate: float = 0.08,
    max_iter: int = 400,
    max_leaf_nodes: int = 31,
    random_state: int = 0,
) -> Pipeline:
    """Station identity goes through a target encoder (BIXI has close to a
    thousand stations, too many for one-hot or native categorical splits).
    The regressor uses a Poisson loss because the target is a count."""
    preprocess = ColumnTransformer(
        [
            ("station", TargetEncoder(
                target_type="continuous",
                cv=KFold(n_splits=5, shuffle=True, random_state=random_state),
            ),
             ["station"]),
            ("numeric", "passthrough", NUMERIC_FEATURES),
        ],
        verbose_feature_names_out=False,
    )
    return Pipeline(
        [
            ("features", FunctionTransformer(add_time_features)),
            ("preprocess", preprocess),
            ("model", HistGradientBoostingRegressor(
                loss="poisson",
                learning_rate=learning_rate,
                max_iter=max_iter,
                max_leaf_nodes=max_leaf_nodes,
                early_stopping=True,
                validation_fraction=0.1,
                random_state=random_state,
            )),
        ]
    )

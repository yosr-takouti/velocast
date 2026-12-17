import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

os.environ.setdefault("MLFLOW_DISABLE_TELEMETRY", "true")
os.environ.setdefault("DO_NOT_TRACK", "true")


@pytest.fixture(scope="session")
def sample_data_dir(tmp_path_factory) -> Path:
    """A small synthetic dataset run through the real ingestion code."""
    data_dir = tmp_path_factory.mktemp("data")
    subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "make_sample_data.py"),
         "--out", str(data_dir / "raw"), "--stations", "8",
         "--start", "2024-05-01", "--end", "2024-07-31"],
        check=True, capture_output=True,
    )
    from velocast.ingest import build_dataset

    build_dataset(
        data_dir / "raw" / "bixi",
        data_dir / "raw" / "weather.csv",
        data_dir / "processed" / "hourly_station_demand.parquet",
    )
    return data_dir


@pytest.fixture(scope="session")
def trained_env(sample_data_dir, tmp_path_factory) -> dict[str, str]:
    """Environment variables pointing at a freshly trained model."""
    work = tmp_path_factory.mktemp("work")
    env = {
        "VELOCAST_DATA_DIR": str(sample_data_dir),
        "VELOCAST_LOCAL_MODEL": str(work / "model.joblib"),
        "MLFLOW_TRACKING_URI": f"sqlite:///{work / 'mlflow.db'}",
    }
    old = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    cwd = os.getcwd()
    os.chdir(work)  # MLflow writes local artifacts relative to the cwd
    try:
        from velocast.config import get_settings
        from velocast.train import run

        run(2, True, {"learning_rate": 0.1, "max_iter": 60, "max_leaf_nodes": 15}, get_settings())
    finally:
        os.chdir(cwd)
    yield env
    for k, v in old.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v

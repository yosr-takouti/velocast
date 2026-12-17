"""Central settings, read from environment variables so the same code runs
locally, in Docker and on EKS without changes."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Montréal-Trudeau airport, the usual reference station for city weather.
MONTREAL_LAT = 45.47
MONTREAL_LON = -73.74
TIMEZONE = "America/Montreal"


@dataclass(frozen=True)
class Settings:
    data_dir: Path = field(
        default_factory=lambda: Path(os.getenv("VELOCAST_DATA_DIR", PROJECT_ROOT / "data"))
    )
    model_name: str = field(
        default_factory=lambda: os.getenv("VELOCAST_MODEL_NAME", "velocast-demand")
    )
    model_alias: str = field(default_factory=lambda: os.getenv("VELOCAST_MODEL_ALIAS", "champion"))
    experiment: str = field(default_factory=lambda: os.getenv("VELOCAST_EXPERIMENT", "velocast"))
    local_model_path: Path = field(
        default_factory=lambda: Path(
            os.getenv("VELOCAST_LOCAL_MODEL", PROJECT_ROOT / "artifacts" / "model.joblib")
        )
    )
    mlflow_tracking_uri: str | None = field(
        default_factory=lambda: os.getenv("MLFLOW_TRACKING_URI")
    )

    # "manual": new versions wait as @challenger; "auto": promote when the gate passes
    promotion_mode: str = field(
        default_factory=lambda: os.getenv("VELOCAST_PROMOTION_MODE", "manual")
    )

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    @property
    def processed_dir(self) -> Path:
        return self.data_dir / "processed"

    @property
    def hourly_path(self) -> Path:
        return self.processed_dir / "hourly_station_demand.parquet"


def get_settings() -> Settings:
    return Settings()

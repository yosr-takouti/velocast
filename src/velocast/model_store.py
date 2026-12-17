"""Loading and saving models. MLflow's registry is the source of truth when a
tracking server is configured; a local joblib file is the fallback so the
service still runs on a laptop or in CI without MLflow."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import joblib

from velocast.config import Settings

log = logging.getLogger(__name__)


@dataclass
class LoadedModel:
    pipeline: Any
    source: str
    version: str


def save_local(pipeline: Any, path: Path, metadata: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(pipeline, path)
    path.with_suffix(".json").write_text(json.dumps(metadata, indent=2, default=str))
    log.info("Saved model to %s", path)


def champion_version(settings: Settings) -> str | None:
    """Version currently holding the serving alias, or None without MLflow."""
    if not settings.mlflow_tracking_uri:
        return None
    import mlflow
    from mlflow import MlflowClient

    mlflow.set_tracking_uri(settings.mlflow_tracking_uri)
    mv = MlflowClient().get_model_version_by_alias(settings.model_name, settings.model_alias)
    return str(mv.version)


def load_model(settings: Settings) -> LoadedModel:
    if settings.mlflow_tracking_uri:
        try:
            import mlflow
            from mlflow import MlflowClient

            mlflow.set_tracking_uri(settings.mlflow_tracking_uri)
            client = MlflowClient()
            mv = client.get_model_version_by_alias(settings.model_name, settings.model_alias)
            uri = f"models:/{settings.model_name}@{settings.model_alias}"
            pipeline = mlflow.sklearn.load_model(uri)
            log.info("Loaded %s (version %s) from MLflow", uri, mv.version)
            return LoadedModel(pipeline, source="mlflow", version=str(mv.version))
        except Exception as exc:  # registry down or alias missing
            log.warning("MLflow load failed (%s), falling back to local file", exc)

    path = settings.local_model_path
    if not path.exists():
        raise FileNotFoundError(
            f"No model found: MLflow unavailable and {path} does not exist. "
            "Run velocast-train first."
        )
    meta_path = path.with_suffix(".json")
    version = "local"
    if meta_path.exists():
        version = str(json.loads(meta_path.read_text()).get("version", "local"))
    return LoadedModel(joblib.load(path), source="local", version=version)

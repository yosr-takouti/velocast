"""Train, evaluate and register the demand model.

Steps:
  1. Time-based split: the last N weeks are held out (a random split, as in the
     PoC notebook, leaks future information and flatters the score).
  2. Compare against a naive baseline (mean per station, weekday type and hour)
     so the score means something.
  3. Log params, metrics and the model to MLflow.
  4. Refit on all data, register the version as @challenger and attach the
     evaluation (holdout RMSE, baseline, champion RMSE) as version tags.
  5. Promotion: the very first model becomes @champion. After that, with
     VELOCAST_PROMOTION_MODE=auto a version passing the gate is promoted at
     once; in manual mode (default) it waits for velocast-promote, run by a
     person or by the approval workflow in GitHub Actions.

Usage:
    velocast-train
    MLFLOW_TRACKING_URI=http://localhost:5000 velocast-train --holdout-weeks 4
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import time
from datetime import UTC, datetime

import numpy as np
import pandas as pd
from sklearn.metrics import mean_absolute_error, mean_poisson_deviance, root_mean_squared_error

from velocast.config import Settings, get_settings
from velocast.features import RAW_COLUMNS, SKOPS_TRUSTED_TYPES, TARGET, build_pipeline
from velocast.model_store import save_local
from velocast.monitoring import build_reference
from velocast.registry import CHALLENGER, check_gate, policy_from_env, promote

log = logging.getLogger(__name__)


def time_split(df: pd.DataFrame, holdout_weeks: int) -> tuple[pd.DataFrame, pd.DataFrame]:
    cutoff = df["hour"].max() - pd.Timedelta(weeks=holdout_weeks)
    return df[df["hour"] <= cutoff], df[df["hour"] > cutoff]


def baseline_predict(train: pd.DataFrame, test: pd.DataFrame) -> np.ndarray:
    """Average departures for the same station, weekend flag and hour of day."""
    def keys(d: pd.DataFrame) -> pd.DataFrame:
        return pd.DataFrame({
            "station": d["station"].values,
            "weekend": (d["hour"].dt.dayofweek >= 5).values,
            "h": d["hour"].dt.hour.values,
        })

    k_train = keys(train).assign(y=train[TARGET].values)
    table = k_train.groupby(["station", "weekend", "h"])["y"].mean().rename("pred").reset_index()
    pred = keys(test).merge(table, on=["station", "weekend", "h"], how="left")["pred"]
    return pred.fillna(train[TARGET].mean()).to_numpy()


def evaluate(y_true: np.ndarray, y_pred: np.ndarray) -> dict[str, float]:
    y_pred = np.clip(y_pred, 1e-6, None)
    return {
        "rmse": float(root_mean_squared_error(y_true, y_pred)),
        "mae": float(mean_absolute_error(y_true, y_pred)),
        "poisson_deviance": float(mean_poisson_deviance(y_true, y_pred)),
    }


def current_champion(settings: Settings, test: pd.DataFrame) -> tuple[str | None, float | None]:
    """Version of the current champion and its RMSE on today's holdout."""
    import mlflow
    from mlflow import MlflowClient
    from mlflow.exceptions import MlflowException

    try:
        mv = MlflowClient().get_model_version_by_alias(settings.model_name, "champion")
    except MlflowException:  # no registered model or no alias yet
        return None, None
    champion = mlflow.sklearn.load_model(f"models:/{settings.model_name}/{mv.version}")
    rmse = evaluate(test[TARGET].to_numpy(), champion.predict(test[RAW_COLUMNS]))["rmse"]
    return str(mv.version), rmse


def run(holdout_weeks: int, refit: bool, params: dict, settings: Settings) -> dict:
    import mlflow
    from mlflow import MlflowClient
    from mlflow.models import infer_signature

    df = pd.read_parquet(settings.hourly_path)
    train, test = time_split(df, holdout_weeks)
    log.info("Train %d rows up to %s, holdout %d rows", len(train), train["hour"].max(), len(test))

    local_db = settings.data_dir.parent / "mlflow.db"
    tracking_uri = settings.mlflow_tracking_uri or f"sqlite:///{local_db}"
    mlflow.set_tracking_uri(tracking_uri)
    mlflow.set_experiment(settings.experiment)

    with mlflow.start_run() as active:
        mlflow.log_params({**params, "holdout_weeks": holdout_weeks, "refit": refit,
                           "train_rows": len(train), "n_stations": df["station"].nunique()})

        base = evaluate(test[TARGET].to_numpy(), baseline_predict(train, test))
        mlflow.log_metrics({f"baseline_{k}": v for k, v in base.items()})

        t0 = time.perf_counter()
        pipe = build_pipeline(**params).fit(train[RAW_COLUMNS], train[TARGET])
        mlflow.log_metric("fit_seconds", time.perf_counter() - t0)

        holdout_pred = pipe.predict(test[RAW_COLUMNS])
        scores = evaluate(test[TARGET].to_numpy(), holdout_pred)
        mlflow.log_metrics({f"holdout_{k}": v for k, v in scores.items()})
        lift = 1 - scores["rmse"] / base["rmse"]
        mlflow.log_metric("rmse_lift_vs_baseline", lift)
        log.info("Holdout %s | baseline %s | lift %.1f%%", scores, base, 100 * lift)

        # Training distribution, kept with the model for drift monitoring.
        reference = build_reference(train, holdout_pred, scores["rmse"])
        mlflow.log_dict(reference, "monitoring/reference_profile.json")

        champion_version, champion_rmse = current_champion(settings, test)
        if champion_rmse is not None:
            mlflow.log_metric("champion_holdout_rmse", champion_rmse)

        if refit:
            pipe = build_pipeline(**params).fit(df[RAW_COLUMNS], df[TARGET])

        sample = df[RAW_COLUMNS].head(5)
        info = mlflow.sklearn.log_model(
            pipe,
            name="model",
            signature=infer_signature(sample, pipe.predict(sample)),
            input_example=sample,
            registered_model_name=settings.model_name,
            skops_trusted_types=SKOPS_TRUSTED_TYPES,
        )
        version = str(info.registered_model_version)
        client = MlflowClient()

        # The evaluation travels with the version, so promotion can be decided
        # later (and elsewhere) without the data.
        eval_tags = {
            "holdout_rmse": scores["rmse"],
            "holdout_mae": scores["mae"],
            "baseline_rmse": base["rmse"],
            "holdout_start": str(test["hour"].min()),
            "data_end": str(df["hour"].max()),
            "run_id": active.info.run_id,
            "git_sha": os.getenv("GITHUB_SHA", os.getenv("GIT_SHA", "unknown")),
        }
        if champion_rmse is not None:
            eval_tags["champion_holdout_rmse"] = champion_rmse
            eval_tags["champion_version_at_eval"] = champion_version
        for k, v in eval_tags.items():
            client.set_model_version_tag(settings.model_name, version, k, str(v))
        client.set_registered_model_alias(settings.model_name, CHALLENGER, version)

        gate = check_gate({k: str(v) for k, v in eval_tags.items()}, policy_from_env())
        if champion_version is None:
            decision = "promoted (first model)"
        elif settings.promotion_mode == "auto" and gate.passed:
            decision = "promoted (auto, gate passed)"
        elif gate.passed:
            decision = "waiting for approval (gate passed)"
        else:
            decision = "rejected by gate"
        promoted = decision.startswith("promoted")
        if promoted:
            promote(client, settings.model_name, version, actor="velocast-train")
        log.info("Version %s: %s | %s", version, decision, " | ".join(gate.reasons))
        mlflow.set_tags({"promoted": str(promoted), "decision": decision})

        metadata = {
            "version": version,
            "run_id": active.info.run_id,
            "trained_at": datetime.now(UTC).isoformat(),
            "data_end": str(df["hour"].max()),
            "holdout": scores,
            "baseline": base,
            "champion_holdout_rmse": champion_rmse,
            "gate_passed": gate.passed,
            "gate_reasons": gate.reasons,
            "decision": decision,
            "promoted": promoted,
        }
        if promoted:
            save_local(pipe, settings.local_model_path, metadata)
            settings.local_model_path.with_name("reference_profile.json").write_text(
                json.dumps(reference, indent=2))
        return metadata


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--holdout-weeks", type=int, default=4)
    p.add_argument("--no-refit", action="store_true",
                   help="Register the model trained without the holdout")
    p.add_argument("--learning-rate", type=float, default=0.08)
    p.add_argument("--max-iter", type=int, default=400)
    p.add_argument("--max-leaf-nodes", type=int, default=31)
    args = p.parse_args(argv)
    params = {"learning_rate": args.learning_rate, "max_iter": args.max_iter,
              "max_leaf_nodes": args.max_leaf_nodes}
    result = run(args.holdout_weeks, not args.no_refit, params, get_settings())
    print(f"Model version {result['version']} | holdout RMSE {result['holdout']['rmse']:.3f} "
          f"| baseline RMSE {result['baseline']['rmse']:.3f} | {result['decision']}")


if __name__ == "__main__":
    main()

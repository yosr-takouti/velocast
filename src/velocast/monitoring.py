"""Drift and live-accuracy monitoring.

Two questions, answered from the prediction logs:

1. Are the inputs (and outputs) still like the training data?
   Population Stability Index (PSI) per feature against a reference profile
   saved with every model at training time. Common reading of PSI:
   under 0.1 stable, 0.1 to 0.25 moderate shift, above 0.25 significant.

2. Is the model still accurate?
   Once the real trips for the predicted hours are ingested, predictions are
   joined with the actual departures and RMSE is compared with the holdout
   RMSE the model had when it was promoted.

Results go to a JSON + markdown report and, optionally, to a Prometheus
Pushgateway so Grafana can chart them and Alertmanager can alert on them.

Usage:
    velocast-monitor --days 7
    velocast-monitor --days 7 --actuals data/processed/hourly_station_demand.parquet \\
        --pushgateway http://prometheus-pushgateway.monitoring:9091
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd

log = logging.getLogger(__name__)

NUMERIC = ["temperature", "precipitation", "wind_speed"]
PSI_WARN = 0.1
PSI_ALERT = 0.25
PREDICTION_BINS = [0, 0.25, 0.5, 1, 2, 3, 5, 8, 13, 21, np.inf]
EPS = 1e-4


# ---------------------------------------------------------------- reference


def _numeric_edges(values: pd.Series, bins: int = 10) -> list[float]:
    qs = np.unique(np.quantile(values.dropna(), np.linspace(0, 1, bins + 1)))
    if len(qs) < 2:  # constant column
        qs = np.array([qs[0] - 0.5, qs[0] + 0.5])
    edges = qs.astype(float).tolist()
    edges[0], edges[-1] = -np.inf, np.inf
    return edges


def _proportions(values: pd.Series, edges: list[float]) -> list[float]:
    counts = pd.cut(values, bins=edges, include_lowest=True, right=True).value_counts(sort=False)
    total = max(int(counts.sum()), 1)
    return (counts.to_numpy() / total).tolist()


def _category_props(values: pd.Series, categories: list) -> list[float]:
    counts = values.value_counts()
    total = max(len(values), 1)
    return [float(counts.get(c, 0)) / total for c in categories]


def build_reference(train: pd.DataFrame, holdout_preds: np.ndarray, holdout_rmse: float,
                    top_stations: int = 50) -> dict:
    """Snapshot of the training distribution, stored with the model."""
    hours = pd.to_datetime(train["hour"])
    station_counts = train.groupby("station")["departures"].sum().sort_values(ascending=False)
    top = [str(s) for s in station_counts.index[:top_stations]]
    ref = {
        "created_at": datetime.now(UTC).isoformat(),
        "rows": int(len(train)),
        "holdout_rmse": float(holdout_rmse),
        "numeric": {},
        "hour_of_day": _category_props(hours.dt.hour, list(range(24))),
        "day_of_week": _category_props(hours.dt.dayofweek, list(range(7))),
        "stations": {"top": top},
        "prediction": _proportions(pd.Series(holdout_preds), PREDICTION_BINS),
    }
    for col in NUMERIC:
        edges = _numeric_edges(train[col])
        ref["numeric"][col] = {"edges": edges, "props": _proportions(train[col], edges)}
    # Station mix measured on rows, top stations plus one "other" bucket.
    st = train["station"].astype(str).where(train["station"].astype(str).isin(top), "__other__")
    ref["stations"]["props"] = _category_props(st, top + ["__other__"])
    return ref


# ---------------------------------------------------------------- drift


def psi(expected: list[float], actual: list[float]) -> float:
    e = np.clip(np.asarray(expected, dtype=float), EPS, None)
    a = np.clip(np.asarray(actual, dtype=float), EPS, None)
    e, a = e / e.sum(), a / a.sum()
    return float(np.sum((a - e) * np.log(a / e)))


def status_for(value: float) -> str:
    if value >= PSI_ALERT:
        return "alert"
    if value >= PSI_WARN:
        return "warn"
    return "ok"


def drift(logs: pd.DataFrame, ref: dict) -> dict[str, dict]:
    hours = pd.to_datetime(logs["hour"])
    out: dict[str, dict] = {}
    for col in NUMERIC:
        spec = ref["numeric"][col]
        out[col] = {"psi": psi(spec["props"], _proportions(logs[col].astype(float), spec["edges"]))}
    out["hour_of_day"] = {"psi": psi(ref["hour_of_day"],
                                     _category_props(hours.dt.hour, list(range(24))))}
    out["day_of_week"] = {"psi": psi(ref["day_of_week"],
                                     _category_props(hours.dt.dayofweek, list(range(7))))}
    top = ref["stations"]["top"]
    st = logs["station"].astype(str).where(logs["station"].astype(str).isin(top), "__other__")
    out["station_mix"] = {"psi": psi(ref["stations"]["props"],
                                     _category_props(st, top + ["__other__"]))}
    out["prediction"] = {"psi": psi(ref["prediction"],
                                    _proportions(logs["expected_departures"].astype(float),
                                                 PREDICTION_BINS))}
    for v in out.values():
        v["psi"] = round(v["psi"], 4)
        v["status"] = status_for(v["psi"])
    return out


# ---------------------------------------------------------------- accuracy


def live_accuracy(logs: pd.DataFrame, actuals: pd.DataFrame, holdout_rmse: float | None) -> dict:
    """Join logged predictions with real departures for the same station-hour."""
    preds = logs.assign(hour=pd.to_datetime(logs["hour"]))
    preds = preds.drop_duplicates(["station", "hour", "model_version"], keep="last")
    act = actuals[["station", "hour", "departures"]].copy()
    act["hour"] = pd.to_datetime(act["hour"])
    joined = preds.merge(act, on=["station", "hour"], how="inner")
    if joined.empty:
        return {"matched_rows": 0}
    err = joined["expected_departures"] - joined["departures"]
    rmse = float(np.sqrt(np.mean(err ** 2)))
    result = {
        "matched_rows": int(len(joined)),
        "rmse": round(rmse, 4),
        "mae": round(float(np.mean(np.abs(err))), 4),
        "bias": round(float(np.mean(err)), 4),  # > 0: the model over-predicts
    }
    if holdout_rmse:
        ratio = rmse / holdout_rmse
        result["rmse_ratio_vs_holdout"] = round(ratio, 3)
        result["status"] = "alert" if ratio > 1.3 else "warn" if ratio > 1.1 else "ok"
    return result


# ---------------------------------------------------------------- report


@dataclass
class Report:
    window_start: str
    window_end: str
    rows: int
    model_versions: list[str]
    drift: dict = field(default_factory=dict)
    accuracy: dict = field(default_factory=dict)

    @property
    def status(self) -> str:
        statuses = [v["status"] for v in self.drift.values()]
        if self.accuracy.get("status"):
            statuses.append(self.accuracy["status"])
        if "alert" in statuses:
            return "alert"
        return "warn" if "warn" in statuses else "ok"

    def to_dict(self) -> dict:
        return {"status": self.status, **self.__dict__}

    def markdown(self) -> str:
        lines = [
            f"# VeloCast monitoring: {self.status.upper()}",
            "",
            f"Window {self.window_start} to {self.window_end}, {self.rows:,} logged predictions, "
            f"model versions {', '.join(self.model_versions) or 'none'}.",
            "",
            "| Feature | PSI | Status |",
            "|---|---|---|",
            *[f"| {k} | {v['psi']:.3f} | {v['status']} |" for k, v in self.drift.items()],
        ]
        if self.accuracy.get("matched_rows"):
            a = self.accuracy
            lines += ["", f"Live accuracy on {a['matched_rows']:,} station-hours with known "
                      f"outcomes: RMSE {a['rmse']:.3f}, MAE {a['mae']:.3f}, bias {a['bias']:+.3f}."]
            if "rmse_ratio_vs_holdout" in a:
                lines.append(f"RMSE is {a['rmse_ratio_vs_holdout']:.2f}x the holdout RMSE "
                             f"({a['status']}).")
        return "\n".join(lines)


def run(logs: pd.DataFrame, ref: dict, start: pd.Timestamp, end: pd.Timestamp,
        actuals: pd.DataFrame | None = None) -> Report:
    report = Report(
        window_start=str(start), window_end=str(end), rows=int(len(logs)),
        model_versions=sorted(logs["model_version"].astype(str).unique().tolist()) if len(logs)
        else [],
    )
    if len(logs) == 0:
        return report
    report.drift = drift(logs, ref)
    if actuals is not None:
        report.accuracy = live_accuracy(logs, actuals, ref.get("holdout_rmse"))
    return report


def push_metrics(report: Report, gateway: str, job: str = "velocast-monitor") -> None:
    from prometheus_client import CollectorRegistry, Gauge, push_to_gateway

    reg = CollectorRegistry()
    g_psi = Gauge("velocast_drift_psi", "PSI against the training profile", ["feature"],
                  registry=reg)
    for feature, v in report.drift.items():
        g_psi.labels(feature).set(v["psi"])
    Gauge("velocast_monitor_rows", "Predictions in the monitoring window",
          registry=reg).set(report.rows)
    acc = report.accuracy
    if acc.get("matched_rows"):
        Gauge("velocast_live_rmse", "RMSE on predictions with known outcomes",
              registry=reg).set(acc["rmse"])
        Gauge("velocast_live_bias", "Mean prediction error (positive = over-prediction)",
              registry=reg).set(acc["bias"])
        if "rmse_ratio_vs_holdout" in acc:
            Gauge("velocast_live_rmse_ratio", "Live RMSE divided by holdout RMSE",
                  registry=reg).set(acc["rmse_ratio_vs_holdout"])
    Gauge("velocast_monitor_last_success_timestamp_seconds", "Last completed monitoring run",
          registry=reg).set_to_current_time()
    push_to_gateway(gateway, job=job, registry=reg)


# ---------------------------------------------------------------- reference loading


def load_reference(path: str | None) -> dict:
    """From a file, or from the run that produced the current @champion."""
    if path:
        return json.loads(Path(path).read_text())
    import mlflow
    from mlflow import MlflowClient

    from velocast.config import get_settings

    os.environ.setdefault("MLFLOW_ENABLE_ARTIFACTS_PROGRESS_BAR", "false")
    s = get_settings()
    if s.mlflow_tracking_uri:
        mlflow.set_tracking_uri(s.mlflow_tracking_uri)
    mv = MlflowClient().get_model_version_by_alias(s.model_name, s.model_alias)
    local = mlflow.artifacts.download_artifacts(
        run_id=mv.run_id, artifact_path="monitoring/reference_profile.json"
    )
    return json.loads(Path(local).read_text())


def main(argv: list[str] | None = None) -> None:
    from velocast.prediction_log import read_logs, sink_from_env

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--days", type=float, default=7)
    p.add_argument("--reference", help="Reference profile JSON (default: from @champion in MLflow)")
    p.add_argument("--actuals", help="Hourly table with real departures, to measure live accuracy")
    p.add_argument("--pushgateway", default=os.getenv("VELOCAST_PUSHGATEWAY_URL"))
    p.add_argument("--out", default="monitoring_report.json")
    p.add_argument("--fail-on-alert", action="store_true")
    args = p.parse_args(argv)

    sink = sink_from_env()
    if sink is None:
        raise SystemExit("Set VELOCAST_PREDICTION_LOG_DIR or VELOCAST_PREDICTION_LOG_BUCKET")
    end = pd.Timestamp(datetime.now(UTC)).tz_localize(None)
    start = end - pd.Timedelta(days=args.days)
    logs = read_logs(sink, start, end,
                     prefix=os.getenv("VELOCAST_PREDICTION_LOG_PREFIX", "predictions/"))
    actuals = pd.read_parquet(args.actuals) if args.actuals else None
    report = run(logs, load_reference(args.reference), start, end, actuals)

    Path(args.out).write_text(json.dumps(report.to_dict(), indent=2))
    print(report.markdown())
    if args.pushgateway and report.rows:
        push_metrics(report, args.pushgateway)
    if args.fail_on_alert and report.status == "alert":
        sys.exit(2)


if __name__ == "__main__":
    main()

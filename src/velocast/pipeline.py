"""Scheduled retraining with Prefect.

    ingest  ->  validate  ->  publish actuals  ->  train + register  ->  report

Each step is a Prefect task with its own retries, so a flaky download is
retried without re-running the whole job, and a failed data check stops the
run before anything reaches the registry. The run ends with a markdown
report in the Prefect UI (and in Slack or Teams if a webhook is configured).

Usage:
    python -m velocast.pipeline run              # one run now
    python -m velocast.pipeline run --skip-ingest
    python -m velocast.pipeline serve            # weekly, Monday 03:00 Montréal time

Environment:
    VELOCAST_TRIPS_DIR       where new BIXI CSV files land (default data/raw/bixi)
    VELOCAST_WEATHER_CSV     local weather file instead of Open-Meteo (optional)
    VELOCAST_RETRAIN_CRON    cron expression for `serve` (default "0 3 * * 1")
    VELOCAST_WEBHOOK_URL     Slack/Teams incoming webhook for the run report (optional)
    VELOCAST_PROMOTION_MODE  manual (default) or auto, see velocast.train
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

import requests
from prefect import flow, get_run_logger, task
from prefect.artifacts import create_markdown_artifact

from velocast.config import TIMEZONE, get_settings
from velocast.validate import DataValidationError, validate_file

DEFAULT_PARAMS = {"learning_rate": 0.08, "max_iter": 400, "max_leaf_nodes": 31}


@task(name="ingest", retries=2, retry_delay_seconds=120)
def ingest_task(trips_dir: str, weather_csv: str | None) -> str:
    from velocast.ingest import build_dataset

    out = get_settings().hourly_path
    build_dataset(Path(trips_dir), Path(weather_csv) if weather_csv else None, out)
    return str(out)


@task(name="validate")
def validate_task(path: str, max_age_days: int | None) -> dict:
    logger = get_run_logger()
    try:
        report = validate_file(Path(path), max_age_days=max_age_days)
    except DataValidationError as exc:
        for err in exc.report.errors:
            logger.error("Data check failed: %s", err)
        raise
    for w in report.warnings:
        logger.warning("Data check warning: %s", w)
    logger.info("Data OK: %s", report.stats)
    return report.to_dict()


@task(name="publish-actuals", retries=2, retry_delay_seconds=30)
def publish_task(path: str) -> str | None:
    """Upload the validated hourly table so the monitoring job can compare
    past predictions with what really happened."""
    bucket = os.getenv("VELOCAST_DATA_BUCKET")
    if not bucket:
        return None
    import boto3

    key = "processed/hourly_station_demand.parquet"
    boto3.client("s3").upload_file(path, bucket, key)
    get_run_logger().info("Published s3://%s/%s", bucket, key)
    return f"s3://{bucket}/{key}"


@task(name="train", retries=1, retry_delay_seconds=60)
def train_task(holdout_weeks: int, params: dict) -> dict:
    from velocast.train import run

    return run(holdout_weeks, True, params, get_settings())


@task(name="report")
def report_task(data: dict, result: dict) -> str:
    holdout, base = result["holdout"], result["baseline"]
    champ = result.get("champion_holdout_rmse")
    lines = [
        f"# VeloCast retrain: version {result['version']}",
        "",
        f"**Decision:** {result['decision']}",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Rows | {data['stats']['rows']:,} |",
        f"| Stations | {data['stats']['stations']} |",
        f"| Data end | {result['data_end']} |",
        f"| Holdout RMSE | {holdout['rmse']:.4f} |",
        f"| Baseline RMSE | {base['rmse']:.4f} |",
        f"| Champion RMSE on same holdout | {champ:.4f} |" if champ else
        "| Champion RMSE on same holdout | none |",
        "",
        "**Gate:**",
        *[f"- {r}" for r in result["gate_reasons"]],
    ]
    if data["warnings"]:
        lines += ["", "**Data warnings:**", *[f"- {w}" for w in data["warnings"]]]
    if result["decision"].startswith("waiting"):
        lines += ["", "Run the *Promote model* workflow in GitHub Actions to put it in production."]
    markdown = "\n".join(lines)

    create_markdown_artifact(markdown=markdown, key="velocast-retrain-report",
                             description="Latest retraining result")

    webhook = os.getenv("VELOCAST_WEBHOOK_URL")
    if webhook:
        try:
            requests.post(webhook, json={"text": markdown}, timeout=10).raise_for_status()
        except requests.RequestException as exc:
            get_run_logger().warning("Webhook failed: %s", exc)
    return markdown


@flow(name="velocast-retrain", log_prints=True)
def retrain(
    skip_ingest: bool = False,
    holdout_weeks: int = 4,
    max_age_days: int | None = None,
    params: dict | None = None,
) -> dict:
    s = get_settings()
    trips_dir = os.getenv("VELOCAST_TRIPS_DIR", str(s.raw_dir / "bixi"))
    weather_csv = os.getenv("VELOCAST_WEATHER_CSV")

    path = str(s.hourly_path) if skip_ingest else ingest_task(trips_dir, weather_csv)
    data = validate_task(path, max_age_days)
    publish_task(path)
    result = train_task(holdout_weeks, params or DEFAULT_PARAMS)
    report_task(data, result)
    return result


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="Run the flow once")
    r.add_argument("--skip-ingest", action="store_true")
    r.add_argument("--holdout-weeks", type=int, default=4)
    sub.add_parser("serve", help="Serve the flow on its weekly schedule")
    args = p.parse_args(argv)

    if args.cmd == "run":
        result = retrain(skip_ingest=args.skip_ingest, holdout_weeks=args.holdout_weeks)
        print(f"version {result['version']}: {result['decision']}")
    else:
        from prefect.schedules import Cron

        cron = os.getenv("VELOCAST_RETRAIN_CRON", "0 3 * * 1")
        retrain.serve(name="weekly", schedules=[Cron(cron, timezone=TIMEZONE)],
                      tags=["velocast", "training"])


if __name__ == "__main__":
    main()

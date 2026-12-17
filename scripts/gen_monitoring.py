"""Single source for alert rules and the Grafana dashboard.

Writes the same definitions in the two formats they are needed in:
    monitoring/alerts.yml                              plain Prometheus (docker compose)
    monitoring/grafana/dashboards/velocast.json        Grafana provisioning (docker compose)
    deploy/base/monitoring/prometheusrule.yaml         PrometheusRule CRD (EKS)
    deploy/base/monitoring/dashboards/velocast.json    loaded by the Grafana sidecar (EKS)

Run after editing, and commit the output. CI fails if the files are stale:
    python scripts/gen_monitoring.py
    python scripts/gen_monitoring.py --check
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]

# ---------------------------------------------------------------- alerts

ALERTS = [
    # Service health
    {
        "alert": "VelocastApiDown",
        "expr": 'sum(up{job=~".*velocast-api.*"}) < 1',
        "for": "5m",
        "severity": "critical",
        "summary": "No VeloCast API target is up",
        "description": "Prometheus cannot scrape any API pod for 5 minutes.",
    },
    {
        "alert": "VelocastApiHighErrorRate",
        "expr": (
            'sum(rate(velocast_http_requests_total{status=~"5.."}[5m]))'
            " / clamp_min(sum(rate(velocast_http_requests_total[5m])), 1e-9) > 0.01"
        ),
        "for": "10m",
        "severity": "critical",
        "summary": "More than 1% of API requests fail",
        "description": "5xx ratio is {{ $value | humanizePercentage }} over the last 5 minutes.",
    },
    {
        "alert": "VelocastPredictLatencyHigh",
        "expr": (
            "histogram_quantile(0.95, sum by (le) "
            '(rate(velocast_http_request_duration_seconds_bucket{route="/predict"}[5m]))) > 0.3'
        ),
        "for": "10m",
        "severity": "warning",
        "summary": "p95 latency of /predict above 300 ms",
        "description": "p95 is {{ $value | humanizeDuration }}.",
    },
    # Batch path
    {
        "alert": "VelocastBatchJobsFailing",
        "expr": 'increase(velocast_batch_jobs_total{outcome="failed"}[30m]) > 0',
        "for": "0m",
        "severity": "warning",
        "summary": "Batch jobs are failing and will be retried, then sent to the DLQ",
        "description": "{{ $value }} failures in the last 30 minutes.",
    },
    {
        "alert": "VelocastBatchBacklog",
        "expr": (
            "histogram_quantile(0.9, sum by (le) "
            "(rate(velocast_batch_queue_wait_seconds_bucket[15m]))) > 600"
        ),
        "for": "15m",
        "severity": "warning",
        "summary": "Batch jobs wait more than 10 minutes in the queue",
        "description": "Workers may be capped at maxReplicaCount or failing to start.",
    },
    # Model quality
    {
        "alert": "VelocastFeatureDrift",
        "expr": "max by (feature) (velocast_drift_psi) > 0.25",
        "for": "0m",
        "severity": "warning",
        "summary": "Significant drift on {{ $labels.feature }}",
        "description": "PSI {{ $value | printf \"%.2f\" }} against the training profile "
                       "(above 0.25). Check the inputs and consider a retrain.",
    },
    {
        "alert": "VelocastAccuracyDegraded",
        "expr": "velocast_live_rmse_ratio > 1.3",
        "for": "0m",
        "severity": "warning",
        "summary": "Live RMSE is 30% worse than at promotion",
        "description": "Live RMSE is {{ $value | printf \"%.2f\" }}x the holdout RMSE.",
    },
    {
        "alert": "VelocastUnknownStations",
        "expr": (
            "sum(rate(velocast_unknown_station_rows_total[1h]))"
            " / clamp_min(sum(rate(velocast_predictions_total[1h])), 1e-9) > 0.05"
        ),
        "for": "30m",
        "severity": "info",
        "summary": "More than 5% of predictions are for stations the model never saw",
        "description": "New stations probably opened: the next retrain will pick them up.",
    },
    # Cost
    {
        "alert": "VelocastJobsOnOnDemand",
        "expr": (
            'count(kube_node_labels{label_karpenter_sh_nodepool="jobs", '
            'label_karpenter_sh_capacity_type="on-demand"}) > 0'
        ),
        "for": "1h",
        "severity": "info",
        "summary": "Batch nodes fell back to on-demand for over an hour",
        "description": "No Spot capacity in the allowed types; consider widening the NodePool.",
    },
    {
        "alert": "VelocastIdleNodes",
        "expr": (
            'count(kube_node_labels{label_karpenter_sh_nodepool="jobs"}) > 0 '
            "unless on() sum(increase(velocast_batch_jobs_total[30m])) > 0 "
            'unless on() count(kube_pod_status_phase{namespace="velocast", phase="Running", '
            'pod=~"velocast-(retrain|monitor).*"} == 1) > 0'
        ),
        "for": "30m",
        "severity": "warning",
        "summary": "Batch nodes are up but no job ran for 30 minutes",
        "description": "No batch job and no retrain or monitor run, yet the Spot pool is "
                       "still up. Consolidation should have removed it: check Karpenter and KEDA.",
    },
    # Monitoring of the monitoring
    {
        "alert": "VelocastMonitorStale",
        "expr": "time() - velocast_monitor_last_success_timestamp_seconds > 2 * 86400",
        "for": "0m",
        "severity": "warning",
        "summary": "The drift job has not completed for 2 days",
        "description": "Check the velocast-monitor CronJob.",
    },
    {
        "alert": "VelocastPredictionLogDropping",
        "expr": 'increase(velocast_prediction_log_rows_total{outcome="dropped"}[15m]) > 0',
        "for": "15m",
        "severity": "warning",
        "summary": "Prediction log rows are being dropped",
        "description": "S3 writes are failing; drift and accuracy checks will have gaps.",
    },
]


def rule(a: dict) -> dict:
    return {
        "alert": a["alert"],
        "expr": a["expr"],
        "for": a["for"],
        "labels": {"severity": a["severity"], "service": "velocast"},
        "annotations": {"summary": a["summary"], "description": a["description"]},
    }


def prometheus_rules() -> dict:
    return {"groups": [{"name": "velocast", "rules": [rule(a) for a in ALERTS]}]}


def prometheus_rule_crd() -> dict:
    return {
        "apiVersion": "monitoring.coreos.com/v1",
        "kind": "PrometheusRule",
        "metadata": {"name": "velocast", "labels": {"release": "kube-prometheus-stack"}},
        "spec": prometheus_rules(),
    }


# ---------------------------------------------------------------- dashboard

DS = {"type": "prometheus", "uid": "${datasource}"}
_next_id = iter(range(1, 1000))


def panel(title, kind, targets, x, y, w=8, h=8, unit=None, **extra):
    p = {
        "id": next(_next_id),
        "title": title,
        "type": kind,
        "datasource": DS,
        "gridPos": {"x": x, "y": y, "w": w, "h": h},
        "targets": [
            {"refId": chr(65 + i), "expr": expr, "legendFormat": legend, "datasource": DS}
            for i, (expr, legend) in enumerate(targets)
        ],
        "fieldConfig": {"defaults": {}, "overrides": []},
        "options": {},
    }
    if unit:
        p["fieldConfig"]["defaults"]["unit"] = unit
    p.update(extra)
    return p


def row(title, y):
    return {"id": next(_next_id), "type": "row", "title": title, "collapsed": False,
            "gridPos": {"x": 0, "y": y, "w": 24, "h": 1}, "panels": []}


def thresholds(*steps):
    return {"mode": "absolute",
            "steps": [{"color": c, "value": v} for v, c in steps]}


def dashboard() -> dict:
    global _next_id
    _next_id = iter(range(1, 1000))
    psi_defaults = {"unit": "none", "min": 0, "max": 0.5,
                    "thresholds": thresholds((None, "green"), (0.1, "yellow"), (0.25, "red"))}
    panels = [
        row("Service", 0),
        panel("Requests per second by status", "timeseries",
              [('sum by (status) (rate(velocast_http_requests_total[5m]))', "{{status}}")],
              0, 1, unit="reqps"),
        panel("/predict latency", "timeseries", [
            ('histogram_quantile(0.5, sum by (le) (rate(velocast_http_request_duration_seconds_bucket{route="/predict"}[5m])))', "p50"),  # noqa: E501
            ('histogram_quantile(0.95, sum by (le) (rate(velocast_http_request_duration_seconds_bucket{route="/predict"}[5m])))', "p95"),  # noqa: E501
            ('histogram_quantile(0.99, sum by (le) (rate(velocast_http_request_duration_seconds_bucket{route="/predict"}[5m])))', "p99"),  # noqa: E501
        ], 8, 1, unit="s"),
        panel("Error ratio (5xx)", "stat", [(
            'sum(rate(velocast_http_requests_total{status=~"5.."}[5m])) / clamp_min(sum(rate(velocast_http_requests_total[5m])), 1e-9)',  # noqa: E501
            "5xx")], 16, 1, w=4, unit="percentunit",
            fieldConfig={"defaults": {"unit": "percentunit",
                                      "thresholds": thresholds((None, "green"), (0.01, "red"))},
                         "overrides": []}),
        panel("Model version served", "stat",
              [("max by (version) (velocast_model_info)", "v{{version}}")], 20, 1, w=4,
              options={"textMode": "name", "colorMode": "none"}),
        row("Model", 9),
        panel("Predictions per second", "timeseries",
              [("sum by (source) (rate(velocast_predictions_total[5m]))", "{{source}}")],
              0, 10, unit="ops"),
        panel("Inference time per call (p95)", "timeseries", [(
            "histogram_quantile(0.95, sum by (le, source) (rate(velocast_inference_duration_seconds_bucket[5m])))",  # noqa: E501
            "{{source}}")], 8, 10, unit="s"),
        panel("Predicted departures (share of predictions per bucket)", "bargauge", [(
            'sum by (le) (increase(velocast_predicted_departures_bucket{source="online"}[1h]))',
            "{{le}}")], 16, 10, options={"displayMode": "gradient", "orientation": "horizontal"},
            fieldConfig={"defaults": {"unit": "short"}, "overrides": []}),
        panel("Input temperature (requests per bucket, last hour)", "bargauge", [(
            "sum by (le) (increase(velocast_input_temperature_celsius_bucket[1h]))", "{{le}}")],
            0, 18, options={"displayMode": "gradient", "orientation": "horizontal"}),
        panel("Unknown station share", "timeseries", [(
            "sum(rate(velocast_unknown_station_rows_total[30m])) / clamp_min(sum(rate(velocast_predictions_total[30m])), 1e-9)",  # noqa: E501
            "unknown")], 8, 18, unit="percentunit"),
        panel("Model reloads", "stat",
              [("sum(increase(velocast_model_reloads_total[24h]))", "last 24 h")], 16, 18, w=8),
        row("Drift and accuracy (daily job)", 26),
        panel("PSI by feature", "bargauge",
              [("max by (feature) (velocast_drift_psi)", "{{feature}}")], 0, 27, w=12,
              options={"displayMode": "lcd", "orientation": "horizontal"},
              fieldConfig={"defaults": psi_defaults, "overrides": []}),
        panel("Live RMSE vs holdout", "stat",
              [("velocast_live_rmse_ratio", "ratio")], 12, 27, w=4,
              fieldConfig={"defaults": {"unit": "none", "decimals": 2, "thresholds": thresholds(
                  (None, "green"), (1.1, "yellow"), (1.3, "red"))}, "overrides": []}),
        panel("Live bias", "stat", [("velocast_live_bias", "bias")], 16, 27, w=4,
              fieldConfig={"defaults": {"unit": "none", "decimals": 3}, "overrides": []}),
        panel("Hours since last drift check", "stat", [(
            "(time() - velocast_monitor_last_success_timestamp_seconds) / 3600", "hours")],
            20, 27, w=4,
            fieldConfig={"defaults": {"unit": "h", "decimals": 1, "thresholds": thresholds(
                (None, "green"), (30, "yellow"), (48, "red"))}, "overrides": []}),
        row("Batch", 35),
        panel("Batch jobs by outcome", "timeseries",
              [("sum by (outcome) (increase(velocast_batch_jobs_total[5m]))", "{{outcome}}")],
              0, 36, unit="short"),
        panel("Queue wait (p90)", "timeseries", [(
            "histogram_quantile(0.9, sum by (le) (rate(velocast_batch_queue_wait_seconds_bucket[15m])))",  # noqa: E501
            "p90")], 8, 36, unit="s"),
        panel("Worker replicas (KEDA)", "timeseries", [(
            'max(kube_deployment_status_replicas{namespace="velocast", deployment="velocast-worker"})',  # noqa: E501
            "replicas")], 16, 36, unit="short"),
        panel("Prediction log rows", "timeseries", [(
            "sum by (outcome) (rate(velocast_prediction_log_rows_total[5m]))", "{{outcome}}")],
            0, 44, w=12, unit="rowsps"),
        row("Cost (OpenCost)", 52),
        panel("Cluster cost per hour", "stat",
              [("sum(node_total_hourly_cost)", "USD/h")], 0, 53, w=6,
              fieldConfig={"defaults": {"unit": "currencyUSD", "decimals": 3}, "overrides": []}),
        panel("Cost per 1,000 predictions (last hour)", "stat", [(
            "sum(node_total_hourly_cost) / clamp_min(sum(rate(velocast_predictions_total[1h])) * 3.6, 1e-9)",  # noqa: E501
            "USD")], 6, 53, w=6,
            fieldConfig={"defaults": {"unit": "currencyUSD", "decimals": 5}, "overrides": []}),
        panel("Nodes by capacity type", "timeseries", [(
            "count by (label_karpenter_sh_capacity_type) (kube_node_labels)",
            "{{label_karpenter_sh_capacity_type}}")], 12, 53, w=6, unit="short"),
        panel("Hourly cost by node pool", "timeseries", [(
            "sum by (label_karpenter_sh_nodepool) (node_total_hourly_cost * on(node) group_left(label_karpenter_sh_nodepool) kube_node_labels)",  # noqa: E501
            "{{label_karpenter_sh_nodepool}}")], 18, 53, w=6, unit="currencyUSD"),
    ]
    return {
        "uid": "velocast-overview",
        "title": "VeloCast",
        "tags": ["velocast", "mlops"],
        "timezone": "America/Montreal",
        "schemaVersion": 39,
        "refresh": "30s",
        "time": {"from": "now-6h", "to": "now"},
        "templating": {"list": [{
            "name": "datasource", "type": "datasource", "query": "prometheus",
            "label": "Prometheus", "current": {},
        }]},
        "panels": panels,
    }


# ---------------------------------------------------------------- write


def outputs() -> dict[Path, str]:
    dash = json.dumps(dashboard(), indent=2) + "\n"
    header = "# Generated by scripts/gen_monitoring.py, do not edit by hand.\n"
    return {
        ROOT / "monitoring/alerts.yml": header + yaml.safe_dump(prometheus_rules(),
                                                                 sort_keys=False, width=120),
        ROOT / "deploy/base/monitoring/prometheusrule.yaml": header + yaml.safe_dump(
            prometheus_rule_crd(), sort_keys=False, width=120),
        ROOT / "monitoring/grafana/dashboards/velocast.json": dash,
        ROOT / "deploy/base/monitoring/dashboards/velocast.json": dash,
    }


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--check", action="store_true")
    args = p.parse_args()
    stale = []
    for path, content in outputs().items():
        if args.check:
            if not path.exists() or path.read_text() != content:
                stale.append(str(path.relative_to(ROOT)))
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
            print("wrote", path.relative_to(ROOT))
    if stale:
        print("Out of date, run scripts/gen_monitoring.py:", *stale, sep="\n  ")
        sys.exit(1)


if __name__ == "__main__":
    main()

"""Cost model: what one day of VeloCast costs, and the cost per 1,000
predictions, for the phase 3 platform ("before") and the phase 5 platform
("after"), at several traffic levels.

Inputs:
  * infra/cost/prices.json   AWS prices (refresh before quoting numbers)
  * ci/benchmark.json        measured throughput per vCPU (scripts/benchmark.py)

The two platforms:

  before  fixed managed node group of on-demand t3.medium, sized for the
          daily peak because nothing adds nodes on demand; managed NAT gateway
  after   two on-demand t3.medium for the platform and the API; Karpenter
          adds Spot nodes only while batch, retrain or monitor jobs run, and
          on-demand nodes only for API peaks; NAT instance instead of the
          managed gateway

Not included (same in both, or small at these volumes): EBS volumes, S3,
SQS, CloudWatch, data transfer, NAT data processing.

Usage:
    velocast-cost                   # markdown table to stdout
    velocast-cost --out ci/cost_report.md
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# Requested vCPU of everything that is not the API or a worker: kube-system,
# ArgoCD, KEDA, Karpenter, MLflow, Prometheus, Grafana, Alertmanager,
# Pushgateway, OpenCost. Summed from the manifests and chart values.
PLATFORM_VCPU = 2.0
API_POD_VCPU = 0.25  # request per API pod
HPA_TARGET = 0.7  # HPA scales out at 70% of the request
API_MIN_PODS = 2
PEAK_FACTOR = 4.0  # peak hour traffic vs the daily average
PEAK_HOURS = 4  # hours per day at peak
BATCH_WINDOW_H = 1.0  # nightly batch must finish within an hour
BATCH_EFFICIENCY = 0.7  # share of node CPU that goes into predictions
NODE_OVERHEAD_H = 0.1  # boot + consolidation per scale-up (about 6 minutes)
JOB_NODE_HOURS_PER_DAY = 0.1 + 0.5 / 7  # monitor daily, retrain weekly


@dataclass(frozen=True)
class Traffic:
    name: str
    online_per_day: int
    batch_rows_per_day: int

    @property
    def total(self) -> int:
        return self.online_per_day + self.batch_rows_per_day


TRAFFIC = [
    Traffic("Pilot: 10k online + nightly forecast of 1,000 stations x 7 days", 10_000, 168_000),
    Traffic("City: 1M online + 5M batch", 1_000_000, 5_000_000),
    Traffic("Large: 20M online + 200M batch", 20_000_000, 200_000_000),
]


@dataclass
class DayCost:
    platform: str
    traffic: Traffic
    items: dict[str, float]

    @property
    def total(self) -> float:
        return sum(self.items.values())

    @property
    def per_1k(self) -> float:
        return self.total / (self.traffic.total / 1000)


def load_inputs(prices_path: Path | None = None, bench_path: Path | None = None):
    prices = json.loads((prices_path or ROOT / "infra/cost/prices.json").read_text())
    bench = json.loads((bench_path or ROOT / "ci/benchmark.json").read_text())
    return prices, bench


def api_vcpu(rps: float, bench: dict) -> float:
    per_pod_rps = bench["online_requests_per_second_per_vcpu"] * API_POD_VCPU * HPA_TARGET
    pods = max(API_MIN_PODS, math.ceil(rps / per_pod_rps))
    return pods * API_POD_VCPU


def batch_vcpu_hours(rows: int, bench: dict) -> float:
    return rows / (bench["batch_rows_per_second_per_vcpu"] * 3600 * BATCH_EFFICIENCY)


def before(t: Traffic, prices: dict, bench: dict) -> DayCost:
    node = prices["instances"]["t3.medium"]
    avg_rps = t.online_per_day / 86400
    batch_peak_vcpu = batch_vcpu_hours(t.batch_rows_per_day, bench) / BATCH_WINDOW_H
    # No autoscaler: the node group must hold the platform, the API at peak
    # and the nightly batch at the same time, all day long.
    peak_vcpu = PLATFORM_VCPU + api_vcpu(avg_rps * PEAK_FACTOR, bench) + batch_peak_vcpu
    nodes = max(2, math.ceil(peak_vcpu / node["allocatable_vcpu"]))
    return DayCost("before", t, {
        "EKS control plane": prices["eks_control_plane"] * 24,
        f"{nodes} x t3.medium on-demand, 24 h": nodes * node["on_demand"] * 24,
        "NAT gateway": prices["nat_gateway"] * 24,
        "RDS db.t4g.micro": prices["rds_db_t4g_micro"] * 24,
    })


def after(t: Traffic, prices: dict, bench: dict) -> DayCost:
    sys_node = prices["instances"]["t3.medium"]
    burst = prices["instances"]["c6a.large"]
    avg_rps = t.online_per_day / 86400

    base_vcpu = PLATFORM_VCPU + api_vcpu(avg_rps, bench)
    sys_nodes = max(2, math.ceil(base_vcpu / sys_node["allocatable_vcpu"]))

    # API peaks use the free room on the platform nodes first; only the rest
    # goes to extra on-demand nodes from Karpenter, during peak hours only.
    surplus = api_vcpu(avg_rps * PEAK_FACTOR, bench) - api_vcpu(avg_rps, bench)
    free = sys_nodes * sys_node["allocatable_vcpu"] - base_vcpu
    overflow = max(0.0, surplus - free)
    peak_nodes = math.ceil(overflow / burst["allocatable_vcpu"]) if overflow > 0 else 0

    # Batch, retrain and monitor on Spot, only while they run.
    spot_hours = (batch_vcpu_hours(t.batch_rows_per_day, bench) / burst["allocatable_vcpu"]
                  + NODE_OVERHEAD_H + JOB_NODE_HOURS_PER_DAY)

    items = {
        "EKS control plane": prices["eks_control_plane"] * 24,
        f"{sys_nodes} x t3.medium on-demand, 24 h": sys_nodes * sys_node["on_demand"] * 24,
        f"Spot c6a.large, {spot_hours:.2f} node-hours": spot_hours * burst["spot"],
        "NAT instance (fck-nat)": prices["nat_instance_t4g_nano"] * 24,
        "RDS db.t4g.micro": prices["rds_db_t4g_micro"] * 24,
    }
    if peak_nodes:
        items[f"{peak_nodes} x c6a.large on-demand, {PEAK_HOURS} h of peak"] = (
            peak_nodes * burst["on_demand"] * PEAK_HOURS)
    return DayCost("after", t, items)


def idle_modes(prices: dict, bench: dict) -> dict[str, float]:
    """Cost per day of an environment nobody is using."""
    running = after(Traffic("idle", 0, 0), prices, bench).total
    asleep = (prices["eks_control_plane"] + prices["nat_instance_t4g_nano"]) * 24
    return {"running, no traffic": running, "asleep (make sleep)": asleep,
            "destroyed (make tf-destroy)": 0.0}


def report(prices: dict, bench: dict) -> str:
    lines = [
        "# VeloCast cost per 1,000 predictions",
        "",
        f"Prices: {prices['region']}, {prices['as_of']}. Throughput measured on one vCPU: "
        f"{bench['batch_rows_per_second_per_vcpu']:,} batch rows/s, "
        f"{bench['online_requests_per_second_per_vcpu']} single-row requests/s.",
        "",
        "| Traffic per day | Before: per day | After: per day | Before: per 1k | "
        "After: per 1k | Saving |",
        "|---|---|---|---|---|---|",
    ]
    details = []
    for t in TRAFFIC:
        b, a = before(t, prices, bench), after(t, prices, bench)
        lines.append(
            f"| {t.name} | ${b.total:,.2f} | ${a.total:,.2f} | ${b.per_1k:.5f} | "
            f"${a.per_1k:.5f} | {1 - a.total / b.total:.0%} |"
        )
        details.append(f"\n**{t.name}**\n")
        for d in (b, a):
            details.append(f"- {d.platform}: " + "; ".join(
                f"{k} ${v:,.2f}" for k, v in d.items.items()))
    idle = ["", "## When nobody is using it", "", "| State | Per day | Per 30 days |",
            "|---|---|---|"]
    for state, day in idle_modes(prices, bench).items():
        idle.append(f"| {state} | ${day:,.2f} | ${day * 30:,.2f} |")
    idle.append("")
    idle.append("Asleep, the EKS control plane is most of the bill. RDS storage and EBS "
                "snapshots are left out, as above.")
    return "\n".join(lines + details + idle) + "\n"


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--prices", type=Path)
    p.add_argument("--benchmark", type=Path)
    p.add_argument("--out", type=Path)
    args = p.parse_args(argv)
    text = report(*load_inputs(args.prices, args.benchmark))
    if args.out:
        args.out.write_text(text)
    print(text)


if __name__ == "__main__":
    main()

"""Refresh infra/cost/prices.json from AWS, then rebuild the cost report.

  * on-demand prices from the AWS Price List API (EC2 instances, RDS, NAT gateway)
  * Spot prices from the EC2 Spot price history of the last 24 hours (median
    of the latest price in each availability zone)

A price that cannot be found keeps its previous value and is listed in the
output, so a partial failure never writes zeros. The weekly workflow
(.github/workflows/refresh-prices.yml) opens a pull request with the result.

Usage:
    python scripts/refresh_prices.py            # write the file
    python scripts/refresh_prices.py --dry-run  # show the changes only
"""

from __future__ import annotations

import argparse
import json
import statistics
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRICES = ROOT / "infra" / "cost" / "prices.json"
LOCATIONS = {"ca-central-1": "Canada (Central)", "us-east-1": "US East (N. Virginia)"}


def _on_demand_usd(price_list: list[str]) -> float | None:
    """Lowest positive hourly on-demand price in a GetProducts result."""
    values = []
    for item in price_list:
        doc = json.loads(item) if isinstance(item, str) else item
        for term in doc.get("terms", {}).get("OnDemand", {}).values():
            for dim in term.get("priceDimensions", {}).values():
                usd = float(dim.get("pricePerUnit", {}).get("USD", 0))
                if usd > 0 and dim.get("unit", "Hrs").lower().startswith("hr"):
                    values.append(usd)
    return min(values) if values else None


def _filters(**kv) -> list[dict]:
    return [{"Type": "TERM_MATCH", "Field": k, "Value": v} for k, v in kv.items()]


def ec2_on_demand(pricing, instance_type: str, location: str) -> float | None:
    resp = pricing.get_products(ServiceCode="AmazonEC2", Filters=_filters(
        instanceType=instance_type, location=location, operatingSystem="Linux",
        tenancy="Shared", preInstalledSw="NA", capacitystatus="Used"), MaxResults=20)
    return _on_demand_usd(resp["PriceList"])


def rds_on_demand(pricing, instance_class: str, location: str) -> float | None:
    resp = pricing.get_products(ServiceCode="AmazonRDS", Filters=_filters(
        instanceType=instance_class, location=location, databaseEngine="PostgreSQL",
        deploymentOption="Single-AZ"), MaxResults=20)
    return _on_demand_usd(resp["PriceList"])


def nat_gateway(pricing, location: str) -> float | None:
    resp = pricing.get_products(ServiceCode="AmazonEC2", Filters=_filters(
        productFamily="NAT Gateway", location=location), MaxResults=20)
    hourly = [p for p in resp["PriceList"]
              if "NatGateway-Hours" in json.dumps(json.loads(p) if isinstance(p, str) else p)]
    return _on_demand_usd(hourly)


def spot(ec2, instance_type: str, now: datetime | None = None) -> float | None:
    now = now or datetime.now(UTC)
    resp = ec2.describe_spot_price_history(
        InstanceTypes=[instance_type], ProductDescriptions=["Linux/UNIX"],
        StartTime=now - timedelta(hours=24), EndTime=now)
    latest: dict[str, tuple[datetime, float]] = {}
    for h in resp.get("SpotPriceHistory", []):
        az, ts, price = h["AvailabilityZone"], h["Timestamp"], float(h["SpotPrice"])
        if az not in latest or ts > latest[az][0]:
            latest[az] = (ts, price)
    return round(statistics.median(p for _, p in latest.values()), 4) if latest else None


def refresh(prices: dict, pricing, ec2) -> tuple[dict, list[str]]:
    new = json.loads(json.dumps(prices))
    loc = LOCATIONS[prices["region"]]
    missing: list[str] = []

    def put(path: tuple, value):
        target = new
        for k in path[:-1]:
            target = target[k]
        if value is None:
            missing.append(".".join(path))
        else:
            target[path[-1]] = round(value, 4)

    for itype in prices["instances"]:
        put(("instances", itype, "on_demand"), ec2_on_demand(pricing, itype, loc))
        put(("instances", itype, "spot"), spot(ec2, itype))
    put(("nat_instance_t4g_nano",), ec2_on_demand(pricing, "t4g.nano", loc))
    put(("rds_db_t4g_micro",), rds_on_demand(pricing, "db.t4g.micro", loc))
    put(("nat_gateway",), nat_gateway(pricing, loc))
    new["as_of"] = datetime.now(UTC).strftime("%Y-%m-%d")
    return new, missing


def diff(old: dict, new: dict, prefix: str = "") -> list[str]:
    out = []
    for k, v in new.items():
        if k.startswith("_") or k in {"sources", "as_of"}:
            continue
        if isinstance(v, dict):
            out += diff(old.get(k, {}), v, f"{prefix}{k}.")
        elif old.get(k) != v:
            out.append(f"{prefix}{k}: {old.get(k)} -> {v}")
    return out


def main() -> None:
    import boto3

    p = argparse.ArgumentParser()
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    old = json.loads(PRICES.read_text())
    # The Price List API is served from us-east-1 whatever region is priced.
    pricing = boto3.client("pricing", region_name="us-east-1")
    ec2 = boto3.client("ec2", region_name=old["region"])
    new, missing = refresh(old, pricing, ec2)

    changes = diff(old, new)
    print("\n".join(changes) or "No price changes.")
    if missing:
        print("Kept previous value for:", ", ".join(missing))
    if not args.dry_run:
        PRICES.write_text(json.dumps(new, indent=2) + "\n")


if __name__ == "__main__":
    main()

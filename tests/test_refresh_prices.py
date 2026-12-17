import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("refresh_prices", ROOT / "scripts/refresh_prices.py")
rp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rp)

NOW = datetime(2026, 12, 12, tzinfo=UTC)


def product(usd: float, usage: str = "BoxUsage") -> str:
    return json.dumps({
        "product": {"attributes": {"usagetype": usage}},
        "terms": {"OnDemand": {"x": {"priceDimensions": {"y": {
            "unit": "Hrs", "pricePerUnit": {"USD": str(usd)}}}}}},
    })


class FakePricing:
    def __init__(self, table):
        self.table = table

    def get_products(self, ServiceCode, Filters, MaxResults):
        f = {x["Field"]: x["Value"] for x in Filters}
        key = f.get("instanceType") or f.get("productFamily")
        return {"PriceList": self.table.get((ServiceCode, key), [])}


class FakeEC2:
    def describe_spot_price_history(self, InstanceTypes, **kw):
        base = {"t3.medium": 0.016, "c6a.large": 0.030}.get(InstanceTypes[0])
        if base is None:
            return {"SpotPriceHistory": []}
        return {"SpotPriceHistory": [
            {"AvailabilityZone": "a", "Timestamp": NOW - timedelta(hours=5), "SpotPrice": "9"},
            {"AvailabilityZone": "a", "Timestamp": NOW, "SpotPrice": str(base)},
            {"AvailabilityZone": "b", "Timestamp": NOW, "SpotPrice": str(base + 0.002)},
            {"AvailabilityZone": "d", "Timestamp": NOW, "SpotPrice": str(base + 0.010)},
        ]}


def test_refresh_updates_found_prices_and_keeps_the_rest():
    old = json.loads((ROOT / "infra/cost/prices.json").read_text())
    pricing = FakePricing({
        ("AmazonEC2", "t3.medium"): [product(0.0470)],
        ("AmazonEC2", "c6a.large"): [product(0.0850), product(0.0)],
        ("AmazonEC2", "t4g.nano"): [product(0.0047)],
        ("AmazonRDS", "db.t4g.micro"): [product(0.0180)],
        ("AmazonEC2", "NAT Gateway"): [product(0.050, "CAN1-NatGateway-Hours"),
                                       product(0.050 * 2, "CAN1-NatGateway-Bytes")],
    })
    new, missing = rp.refresh(old, pricing, FakeEC2())

    assert new["instances"]["t3.medium"]["on_demand"] == 0.047
    assert new["instances"]["t3.medium"]["spot"] == 0.018  # median of latest per AZ
    assert new["instances"]["c6a.large"]["on_demand"] == 0.085  # zero prices ignored
    assert new["rds_db_t4g_micro"] == 0.018
    assert new["nat_gateway"] == 0.05
    # m6a.large is in the file but not in the fake API: old values kept.
    assert new["instances"]["m6a.large"] == old["instances"]["m6a.large"]
    assert "instances.m6a.large.on_demand" in missing
    assert new["sources"] == old["sources"]


def test_diff_lists_changes_only():
    assert rp.diff({"a": 1, "b": {"c": 2}}, {"a": 1, "b": {"c": 3}}) == ["b.c: 2 -> 3"]

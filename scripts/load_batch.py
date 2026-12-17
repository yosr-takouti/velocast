"""Send a burst of batch jobs to the API to watch KEDA scale the workers.

    kubectl -n velocast port-forward svc/velocast-api 8000:80 &
    python scripts/load_batch.py --jobs 60 --rows 5000
    kubectl -n velocast get deploy velocast-worker -w     # 0 -> N -> 0

Each job asks for every station in --stations over the next --rows hours.
"""

from __future__ import annotations

import argparse
import time
from datetime import datetime, timedelta

import httpx


def build_items(rows: int, stations: int) -> list[dict]:
    start = datetime(2025, 7, 1, 0, 0)
    items = []
    for i in range(rows):
        items.append({
            "station": f"Station {i % stations + 1:03d}",
            "hour": (start + timedelta(hours=i // stations)).isoformat(),
            "temperature": 22.0,
            "precipitation": 0.0,
            "wind_speed": 12.0,
        })
    return items


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--url", default="http://localhost:8000")
    p.add_argument("--jobs", type=int, default=50)
    p.add_argument("--rows", type=int, default=5000)
    p.add_argument("--stations", type=int, default=40)
    p.add_argument("--wait", action="store_true", help="Poll until every job is done")
    args = p.parse_args()

    items = build_items(args.rows, args.stations)
    client = httpx.Client(base_url=args.url, timeout=60)
    t0 = time.perf_counter()
    job_ids = []
    for _ in range(args.jobs):
        r = client.post("/batch", json={"items": items})
        r.raise_for_status()
        job_ids.append(r.json()["job_id"])
    print(f"Submitted {len(job_ids)} jobs x {args.rows} rows in {time.perf_counter() - t0:.1f}s")

    if not args.wait:
        return
    pending = set(job_ids)
    while pending:
        time.sleep(5)
        for job_id in list(pending):
            if client.get(f"/batch/{job_id}").json()["status"] in {"done", "failed"}:
                pending.discard(job_id)
        print(f"{len(job_ids) - len(pending)}/{len(job_ids)} done "
              f"after {time.perf_counter() - t0:.0f}s")


if __name__ == "__main__":
    main()

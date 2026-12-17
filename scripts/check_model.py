"""Model regression check for pull requests.

Trains on the fixed synthetic sample and compares the holdout metrics with
ci/reference_metrics.json. A code change that makes the model noticeably
worse fails the build before it is merged, the same way a failing unit test
would.

Usage:
    python scripts/check_model.py              # compare, exit 1 on regression
    python scripts/check_model.py --update     # accept the current numbers as the new reference
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REFERENCE = ROOT / "ci" / "reference_metrics.json"


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--update", action="store_true")
    p.add_argument("--tolerance", type=float, default=0.05,
                   help="Allowed relative increase in RMSE and MAE (default 5%%)")
    args = p.parse_args()

    work = Path(tempfile.mkdtemp(prefix="velocast-check-"))
    os.environ["MLFLOW_TRACKING_URI"] = f"sqlite:///{work / 'mlflow.db'}"
    os.environ["VELOCAST_LOCAL_MODEL"] = str(work / "model.joblib")
    os.environ.setdefault("VELOCAST_DATA_DIR", str(ROOT / "data"))
    os.chdir(work)

    from velocast.config import get_settings
    from velocast.train import run

    result = run(4, False, {"learning_rate": 0.08, "max_iter": 400, "max_leaf_nodes": 31},
                 get_settings())
    current = {"rmse": result["holdout"]["rmse"], "mae": result["holdout"]["mae"],
               "baseline_rmse": result["baseline"]["rmse"]}

    if args.update or not REFERENCE.exists():
        REFERENCE.parent.mkdir(exist_ok=True)
        REFERENCE.write_text(json.dumps({k: round(v, 4) for k, v in current.items()}, indent=2)
                             + "\n")
        print(f"Reference written: {current}")
        return

    ref = json.loads(REFERENCE.read_text())
    rows, failed = [], False
    for metric in ("rmse", "mae"):
        change = current[metric] / ref[metric] - 1
        ok = change <= args.tolerance
        failed |= not ok
        rows.append(f"| {metric.upper()} | {ref[metric]:.4f} | {current[metric]:.4f} "
                    f"| {change:+.1%} | {'ok' if ok else 'REGRESSION'} |")

    table = ["## Model check on the synthetic sample", "",
             "| Metric | Reference | This change | Delta | Status |", "|---|---|---|---|---|",
             *rows, "", f"Tolerance: {args.tolerance:.0%} increase."]
    print("\n".join(table))
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if summary:
        Path(summary).write_text("\n".join(table) + "\n", encoding="utf-8")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()

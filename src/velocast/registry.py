"""Model promotion and rollback on top of MLflow registry aliases.

Aliases used:
    @champion    the version the API serves
    @challenger  the most recent trained version waiting for a decision
    @previous    the champion before the last promotion, kept for rollback

Every trained version carries its evaluation as tags (holdout RMSE, the
baseline RMSE and the champion's RMSE on the same holdout). Promotion reads
those tags, so it needs neither the training data nor a GPU: it can run in a
GitHub Actions job behind a manual approval.

Usage:
    velocast-promote                      # promote @challenger if it passes the gate
    velocast-promote --version 7 --force  # promote a given version, skip the gate
    velocast-promote --rollback           # put @previous back as @champion
    velocast-promote --dry-run
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime

from velocast.config import Settings, get_settings

log = logging.getLogger(__name__)

CHALLENGER = "challenger"
PREVIOUS = "previous"


@dataclass(frozen=True)
class GatePolicy:
    # Challenger RMSE must be at least this fraction lower than the champion's.
    min_improvement: float = 0.01
    # Challenger RMSE must be at most this fraction of the naive baseline RMSE.
    max_baseline_ratio: float = 0.9


@dataclass
class GateResult:
    passed: bool
    reasons: list[str] = field(default_factory=list)


def check_gate(tags: dict[str, str], policy: GatePolicy) -> GateResult:
    """Decide from the evaluation tags written by velocast-train."""
    try:
        rmse = float(tags["holdout_rmse"])
        baseline = float(tags["baseline_rmse"])
    except (KeyError, ValueError):
        return GateResult(False, ["version has no evaluation tags, was it trained by velocast?"])

    reasons, passed = [], True
    ratio = rmse / baseline
    if ratio > policy.max_baseline_ratio:
        passed = False
        reasons.append(
            f"RMSE {rmse:.4f} is {ratio:.0%} of baseline {baseline:.4f} "
            f"(limit {policy.max_baseline_ratio:.0%})"
        )
    else:
        reasons.append(f"beats baseline: {rmse:.4f} vs {baseline:.4f}")

    champ = tags.get("champion_holdout_rmse")
    if champ:
        champ = float(champ)
        gain = 1 - rmse / champ
        if gain < policy.min_improvement:
            passed = False
            reasons.append(
                f"improvement over champion is {gain:.1%} "
                f"(needs {policy.min_improvement:.1%}): {rmse:.4f} vs {champ:.4f}"
            )
        else:
            reasons.append(f"beats champion by {gain:.1%}: {rmse:.4f} vs {champ:.4f}")
    else:
        reasons.append("no champion at evaluation time")
    return GateResult(passed, reasons)


def _alias_version(client, name: str, alias: str) -> str | None:
    from mlflow.exceptions import MlflowException

    try:
        return str(client.get_model_version_by_alias(name, alias).version)
    except MlflowException:
        return None


def promote(client, name: str, version: str, actor: str = "local") -> dict:
    """Move @champion to `version` and keep the old champion as @previous."""
    old = _alias_version(client, name, "champion")
    if old == version:
        return {"changed": False, "champion": version, "previous": old}
    if old is not None:
        client.set_registered_model_alias(name, PREVIOUS, old)
    client.set_registered_model_alias(name, "champion", version)
    if _alias_version(client, name, CHALLENGER) == version:
        client.delete_registered_model_alias(name, CHALLENGER)
    client.set_model_version_tag(name, version, "promoted_at", datetime.now(UTC).isoformat())
    client.set_model_version_tag(name, version, "promoted_by", actor)
    log.info("@champion: %s -> %s", old, version)
    return {"changed": True, "champion": version, "previous": old}


def rollback(client, name: str, actor: str = "local") -> dict:
    prev = _alias_version(client, name, PREVIOUS)
    if prev is None:
        raise RuntimeError("No @previous version to roll back to")
    current = _alias_version(client, name, "champion")
    client.set_registered_model_alias(name, "champion", prev)
    if current is not None:
        client.set_registered_model_alias(name, PREVIOUS, current)
        client.set_model_version_tag(name, current, "rolled_back_at", datetime.now(UTC).isoformat())
        client.set_model_version_tag(name, current, "rolled_back_by", actor)
    log.info("Rolled back @champion: %s -> %s", current, prev)
    return {"changed": True, "champion": prev, "previous": current}


def policy_from_env() -> GatePolicy:
    return GatePolicy(
        min_improvement=float(os.getenv("VELOCAST_MIN_IMPROVEMENT", "0.01")),
        max_baseline_ratio=float(os.getenv("VELOCAST_MAX_BASELINE_RATIO", "0.9")),
    )


def _write_github_summary(lines: list[str]) -> None:
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")


def run_cli(args: argparse.Namespace, settings: Settings) -> dict:
    import mlflow
    from mlflow import MlflowClient

    if settings.mlflow_tracking_uri:
        mlflow.set_tracking_uri(settings.mlflow_tracking_uri)
    client = MlflowClient()
    name = settings.model_name
    actor = os.getenv("GITHUB_ACTOR", os.getenv("USER", "local"))

    if args.rollback:
        if args.dry_run:
            return {"action": "rollback", "dry_run": True,
                    "would_restore": _alias_version(client, name, PREVIOUS)}
        return {"action": "rollback", **rollback(client, name, actor)}

    version = args.version or _alias_version(client, name, CHALLENGER)
    if version is None:
        return {"action": "promote", "changed": False, "reason": "no @challenger to promote"}

    tags = client.get_model_version(name, version).tags
    gate = check_gate(tags, policy_from_env())
    result = {"action": "promote", "version": version, "gate_passed": gate.passed,
              "reasons": gate.reasons, "forced": args.force}

    if not gate.passed and not args.force:
        result["changed"] = False
    elif args.dry_run:
        result["changed"] = False
        result["dry_run"] = True
    else:
        result.update(promote(client, name, version, actor))
    return result


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--version", help="Version to promote (default: @challenger)")
    p.add_argument("--force", action="store_true", help="Promote even if the gate fails")
    p.add_argument("--rollback", action="store_true", help="Restore @previous as @champion")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--fail-on-reject", action="store_true",
                   help="Exit with code 1 when the gate rejects the version (useful in CI)")
    args = p.parse_args(argv)

    try:
        result = run_cli(args, get_settings())
    except RuntimeError as exc:
        log.error("%s", exc)
        _write_github_summary(["## Model rollback", "", f"- failed: {exc}"])
        sys.exit(1)
    print(json.dumps(result, indent=2))

    lines = [f"## Model {result['action']}", ""]
    for key in ("version", "gate_passed", "changed", "champion", "previous", "forced"):
        if key in result:
            lines.append(f"- **{key}**: {result[key]}")
    for reason in result.get("reasons", []):
        lines.append(f"- {reason}")
    _write_github_summary(lines)

    rejected = result["action"] == "promote" and result.get("gate_passed") is False
    if args.fail_on_reject and rejected and not args.force:
        sys.exit(1)


if __name__ == "__main__":
    main()

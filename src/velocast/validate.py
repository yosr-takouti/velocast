"""Data quality checks that run before every training job.

A scheduled retrain that silently trains on a broken file is worse than no
retrain at all, so the pipeline stops on hard errors (missing columns,
negative counts, duplicated rows, weather gaps) and only warns on softer
signals (a sudden drop in volume, stale data).

Usage:
    velocast-validate
    velocast-validate --path data/processed/hourly_station_demand.parquet --max-age-days 10
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

import pandas as pd

from velocast.config import get_settings

REQUIRED = {
    "station": "object",
    "hour": "datetime64",
    "departures": "int",
    "temperature": "float",
    "precipitation": "float",
    "wind_speed": "float",
}


class DataValidationError(RuntimeError):
    def __init__(self, report: ValidationReport):
        super().__init__("; ".join(report.errors))
        self.report = report


@dataclass
class ValidationReport:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    stats: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict:
        return {"ok": self.ok, **asdict(self)}


def _dtype_matches(series: pd.Series, expected: str) -> bool:
    if expected == "datetime64":
        return pd.api.types.is_datetime64_any_dtype(series)
    if expected == "int":
        return pd.api.types.is_integer_dtype(series)
    if expected == "float":
        return pd.api.types.is_numeric_dtype(series)
    return pd.api.types.is_object_dtype(series) or pd.api.types.is_string_dtype(series)


def validate(
    df: pd.DataFrame,
    min_rows: int = 1_000,
    min_stations: int = 5,
    max_age_days: int | None = None,
    now: pd.Timestamp | None = None,
    volume_drop_warn: float = 0.5,
) -> ValidationReport:
    r = ValidationReport()

    missing = [c for c in REQUIRED if c not in df.columns]
    if missing:
        r.errors.append(f"missing columns: {missing}")
        return r
    for col, expected in REQUIRED.items():
        if not _dtype_matches(df[col], expected):
            r.errors.append(f"column {col} has dtype {df[col].dtype}, expected {expected}")
    if r.errors:
        return r

    r.stats = {
        "rows": int(len(df)),
        "stations": int(df["station"].nunique()),
        "start": str(df["hour"].min()),
        "end": str(df["hour"].max()),
        "total_departures": int(df["departures"].sum()),
    }

    if len(df) < min_rows:
        r.errors.append(f"only {len(df)} rows, expected at least {min_rows}")
    if r.stats["stations"] < min_stations:
        r.errors.append(f"only {r.stats['stations']} stations, expected at least {min_stations}")

    nulls = df[list(REQUIRED)].isna().sum()
    for col, n in nulls[nulls > 0].items():
        r.errors.append(f"{n} null values in {col}")

    if (df["departures"] < 0).any():
        r.errors.append("negative departure counts")
    if (df["precipitation"] < 0).any():
        r.errors.append("negative precipitation")
    out_of_range = ~df["temperature"].between(-45, 45)
    if out_of_range.any():
        r.errors.append(f"{int(out_of_range.sum())} temperatures outside [-45, 45] C")

    dupes = int(df.duplicated(["station", "hour"]).sum())
    if dupes:
        r.errors.append(f"{dupes} duplicated (station, hour) rows")

    if max_age_days is not None:
        now = now or pd.Timestamp.now()
        age = (now - df["hour"].max()).days
        r.stats["age_days"] = int(age)
        if age > max_age_days:
            r.warnings.append(f"latest data is {age} days old (limit {max_age_days})")

    # Volume check: last 7 days against the median of the 4 weeks before.
    end = df["hour"].max()
    weekly = (
        df[df["hour"] > end - pd.Timedelta(weeks=5)]
        .assign(week=lambda d: (end - d["hour"]).dt.days // 7)
        .groupby("week")["departures"].sum()
    )
    if len(weekly) >= 5 and weekly.iloc[1:5].median() > 0:
        ratio = float(weekly.iloc[0] / weekly.iloc[1:5].median())
        r.stats["last_week_volume_ratio"] = round(ratio, 3)
        if ratio < volume_drop_warn:
            r.warnings.append(
                f"last week's volume is {ratio:.0%} of the recent median, check the source files"
            )

    return r


def validate_file(path: Path, **kwargs) -> ValidationReport:
    report = validate(pd.read_parquet(path), **kwargs)
    if not report.ok:
        raise DataValidationError(report)
    return report


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--path", type=Path, default=get_settings().hourly_path)
    p.add_argument("--max-age-days", type=int, default=None)
    p.add_argument("--min-rows", type=int, default=1_000)
    args = p.parse_args(argv)
    report = validate(
        pd.read_parquet(args.path), min_rows=args.min_rows, max_age_days=args.max_age_days
    )
    print(json.dumps(report.to_dict(), indent=2))
    sys.exit(0 if report.ok else 1)


if __name__ == "__main__":
    main()

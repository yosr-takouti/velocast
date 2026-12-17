"""Generate a small synthetic dataset in the real BIXI 2022+ file layout, plus
a matching weather file. Useful for CI, unit tests and working offline. The
patterns (commute peaks, weekend afternoons, rain and cold suppressing rides)
are made up but realistic enough to exercise the whole pipeline.

Usage:
    python scripts/make_sample_data.py --out data/raw --stations 40
"""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

NEIGHBOURHOODS = [
    "Plateau-Mont-Royal", "Ville-Marie", "Rosemont", "Le Sud-Ouest",
    "Villeray", "Outremont", "Verdun", "Hochelaga",
]


def make_weather(hours: pd.DatetimeIndex, rng: np.random.Generator) -> pd.DataFrame:
    doy = hours.dayofyear.to_numpy()
    hod = hours.hour.to_numpy()
    seasonal = 8 + 14 * np.cos((doy - 200) / 365 * 2 * np.pi)
    daily = 5 * np.sin((hod - 9) / 24 * 2 * np.pi)
    temperature = seasonal + daily + rng.normal(0, 2.5, len(hours))

    rainy_day = rng.random(len(pd.unique(hours.normalize()))) < 0.28
    day_idx = pd.factorize(hours.normalize())[0]
    precipitation = np.where(
        rainy_day[day_idx] & (rng.random(len(hours)) < 0.35),
        rng.gamma(1.2, 1.5, len(hours)),
        0.0,
    )
    wind = np.clip(rng.normal(14, 6, len(hours)), 0, None)
    return pd.DataFrame(
        {
            "hour": hours,
            "temperature": temperature.round(1),
            "precipitation": precipitation.round(1),
            "wind_speed": wind.round(1),
        }
    )


def hourly_profile(hours: pd.DatetimeIndex) -> np.ndarray:
    h = hours.hour.to_numpy()
    weekend = hours.dayofweek.to_numpy() >= 5
    commute = 1.6 * np.exp(-((h - 8) ** 2) / 2) + 2.0 * np.exp(-((h - 17) ** 2) / 3)
    leisure = 1.4 * np.exp(-((h - 14) ** 2) / 10)
    night = np.where((h >= 1) & (h <= 5), 0.05, 0.25)
    return np.where(weekend, leisure, commute + 0.3) + night


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--out", type=Path, default=Path("data/raw"))
    p.add_argument("--stations", type=int, default=40)
    p.add_argument("--start", default="2024-04-15")
    p.add_argument("--end", default="2024-10-31")
    p.add_argument("--seed", type=int, default=7)
    args = p.parse_args()

    rng = np.random.default_rng(args.seed)
    hours = pd.date_range(args.start, f"{args.end} 23:00", freq="h")
    weather = make_weather(hours, rng)

    temp = weather["temperature"].to_numpy()
    rain = weather["precipitation"].to_numpy()
    weather_factor = np.clip((temp - 2) / 18, 0.05, 1.3) * np.exp(-0.6 * rain)
    base_shape = hourly_profile(hours) * weather_factor

    rows = []
    for i in range(args.stations):
        hood = NEIGHBOURHOODS[i % len(NEIGHBOURHOODS)]
        name = f"Station {i + 1:03d} ({hood})"
        popularity = rng.lognormal(mean=0.0, sigma=0.6)
        lam = base_shape * popularity * 3.0
        n = rng.poisson(lam)
        hour_idx = np.repeat(np.arange(len(hours)), n)
        offsets = rng.integers(0, 3600, len(hour_idx))
        local = hours[hour_idx] + pd.to_timedelta(offsets, unit="s")
        utc = local.tz_localize("America/Montreal", ambiguous="NaT", nonexistent="NaT")
        epoch = pd.Timestamp("1970-01-01", tz="UTC")
        ms = ((utc - epoch) // pd.Timedelta(milliseconds=1)).to_numpy()
        keep = ~pd.isna(utc)
        start_ms = ms[keep].astype("int64")
        rows.append(
            pd.DataFrame(
                {
                    "STARTSTATIONNAME": name,
                    "STARTSTATIONARRONDISSEMENT": hood,
                    "STARTTIMEMS": start_ms,
                    "ENDTIMEMS": start_ms + rng.integers(240_000, 1_800_000, len(start_ms)),
                }
            )
        )

    trips = pd.concat(rows, ignore_index=True).sort_values("STARTTIMEMS")
    (args.out / "bixi").mkdir(parents=True, exist_ok=True)
    trips.to_csv(args.out / "bixi" / "sample_trips.csv", index=False)
    weather.to_csv(args.out / "weather.csv", index=False)
    print(f"Wrote {len(trips):,} trips for {args.stations} stations to {args.out}")


if __name__ == "__main__":
    main()

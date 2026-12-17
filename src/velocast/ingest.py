"""Turn raw BIXI trip files and hourly weather into one tidy training table:
one row per (station, hour) with the number of departures and the weather.

BIXI changed its file format in 2022, so both layouts are supported:
  * 2022 and later: STARTSTATIONNAME, STARTTIMEMS (epoch milliseconds), ...
  * 2014 to 2021: start_date, emplacement_pk_start (or start_station_code), ...

Usage:
    velocast-ingest --trips-dir data/raw/bixi
    velocast-ingest --trips-dir data/raw/bixi --weather-csv data/raw/weather.csv
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

import pandas as pd
import requests

from velocast.config import MONTREAL_LAT, MONTREAL_LON, TIMEZONE, get_settings

log = logging.getLogger(__name__)

OPEN_METEO_ARCHIVE = "https://archive-api.open-meteo.com/v1/archive"
WEATHER_VARS = ["temperature_2m", "precipitation", "wind_speed_10m"]


# ---------------------------------------------------------------- trips


def normalize_trips(df: pd.DataFrame) -> pd.DataFrame:
    """Map either BIXI layout onto two columns: station (str) and start_time
    (naive local Montréal time)."""
    cols = {c.lower(): c for c in df.columns}

    if "starttimems" in cols:
        start = pd.to_datetime(df[cols["starttimems"]], unit="ms", utc=True)
        start = start.dt.tz_convert(TIMEZONE).dt.tz_localize(None)
        station = df[cols["startstationname"]]
    elif "start_date" in cols:
        start = pd.to_datetime(df[cols["start_date"]])
        key = next(
            (cols[k] for k in ("emplacement_pk_start", "start_station_code") if k in cols),
            None,
        )
        if key is None:
            raise ValueError("Pre-2022 BIXI file without a start station column")
        station = df[key]
    else:
        raise ValueError(f"Unrecognized BIXI file layout, columns: {list(df.columns)[:8]}")

    out = pd.DataFrame({"station": station.astype(str).str.strip(), "start_time": start})
    out = out.dropna()
    return out[out["station"].ne("") & out["station"].ne("nan")]


def load_trips(trips_dir: Path) -> pd.DataFrame:
    files = sorted(trips_dir.glob("*.csv"))
    if not files:
        raise FileNotFoundError(f"No CSV files found in {trips_dir}")
    frames = []
    for f in files:
        log.info("Reading %s", f.name)
        frames.append(normalize_trips(pd.read_csv(f, low_memory=False)))
    trips = pd.concat(frames, ignore_index=True)
    log.info("Loaded %d trips from %d files", len(trips), len(files))
    return trips


def hourly_station_counts(trips: pd.DataFrame) -> pd.DataFrame:
    """Count departures per station and hour, and fill the hours with zero
    departures. Zeros matter: without them the model never learns that a
    station can be quiet. Each station is only filled between its first and
    last observed day, so stations that opened or closed mid season are not
    padded with fake zeros."""
    t = trips.assign(hour=trips["start_time"].dt.floor("h"))
    counts = t.groupby(["station", "hour"]).size().rename("departures").reset_index()

    # Hours when the network was operating at all (BIXI closes in winter).
    active_hours = pd.DatetimeIndex(sorted(counts["hour"].unique()))
    active_days = pd.Series(active_hours.normalize().unique())
    all_hours = pd.DatetimeIndex(
        [d + pd.Timedelta(hours=h) for d in active_days for h in range(24)]
    )

    span = counts.groupby("station")["hour"].agg(["min", "max"])
    pieces = []
    for station, (first, last) in span.iterrows():
        hours = all_hours[
            (all_hours >= first.normalize())
            & (all_hours < last.normalize() + pd.Timedelta(days=1))
        ]
        pieces.append(pd.DataFrame({"station": station, "hour": hours}))
    grid = pd.concat(pieces, ignore_index=True)

    out = grid.merge(counts, on=["station", "hour"], how="left")
    out["departures"] = out["departures"].fillna(0).astype("int32")
    return out


# ---------------------------------------------------------------- weather


def fetch_weather(start: str, end: str) -> pd.DataFrame:
    """Hourly historical weather for Montréal from the Open-Meteo archive
    (free, no API key)."""
    params = {
        "latitude": MONTREAL_LAT,
        "longitude": MONTREAL_LON,
        "start_date": start,
        "end_date": end,
        "hourly": ",".join(WEATHER_VARS),
        "timezone": TIMEZONE,
    }
    resp = requests.get(OPEN_METEO_ARCHIVE, params=params, timeout=60)
    resp.raise_for_status()
    hourly = resp.json()["hourly"]
    return pd.DataFrame(
        {
            "hour": pd.to_datetime(hourly["time"]),
            "temperature": hourly["temperature_2m"],
            "precipitation": hourly["precipitation"],
            "wind_speed": hourly["wind_speed_10m"],
        }
    )


def load_weather_csv(path: Path) -> pd.DataFrame:
    w = pd.read_csv(path, parse_dates=["hour"])
    missing = {"hour", "temperature", "precipitation", "wind_speed"} - set(w.columns)
    if missing:
        raise ValueError(f"Weather file is missing columns: {sorted(missing)}")
    return w


# ---------------------------------------------------------------- pipeline


def build_dataset(trips_dir: Path, weather_csv: Path | None, out_path: Path) -> pd.DataFrame:
    hourly = hourly_station_counts(load_trips(trips_dir))

    if weather_csv is not None:
        weather = load_weather_csv(weather_csv)
    else:
        start = hourly["hour"].min().strftime("%Y-%m-%d")
        end = hourly["hour"].max().strftime("%Y-%m-%d")
        log.info("Fetching weather %s to %s from Open-Meteo", start, end)
        weather = fetch_weather(start, end)
        weather_cache = out_path.parent.parent / "raw" / "weather.csv"
        weather_cache.parent.mkdir(parents=True, exist_ok=True)
        weather.to_csv(weather_cache, index=False)

    data = hourly.merge(weather, on="hour", how="left")
    n_missing = int(data["temperature"].isna().sum())
    if n_missing > 0.05 * len(data):
        raise ValueError(
            f"{n_missing} of {len(data)} rows have no weather: check that the weather "
            "file covers the same dates as the trips"
        )
    if n_missing:
        log.warning("%d rows without weather, interpolating", n_missing)
        data = data.sort_values("hour")
        for col in ("temperature", "precipitation", "wind_speed"):
            data[col] = data[col].interpolate(limit_direction="both")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    data.to_parquet(out_path, index=False)
    log.info(
        "Wrote %s: %d rows, %d stations", out_path, len(data), data["station"].nunique()
    )
    return data


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    s = get_settings()
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--trips-dir", type=Path, default=s.raw_dir / "bixi")
    p.add_argument("--weather-csv", type=Path, default=None,
                   help="Use a local weather file instead of calling Open-Meteo")
    p.add_argument("--out", type=Path, default=s.hourly_path)
    args = p.parse_args(argv)
    build_dataset(args.trips_dir, args.weather_csv, args.out)


if __name__ == "__main__":
    main()

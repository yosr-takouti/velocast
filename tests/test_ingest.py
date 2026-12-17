import pandas as pd
import pytest

from velocast.ingest import hourly_station_counts, normalize_trips


def test_new_layout_converts_epoch_ms_to_montreal_time():
    # 2024-07-01 12:30 UTC is 08:30 in Montréal (EDT, UTC-4)
    raw = pd.DataFrame({"STARTSTATIONNAME": ["A"], "STARTTIMEMS": [1719837000000]})
    out = normalize_trips(raw)
    assert out.loc[0, "start_time"] == pd.Timestamp("2024-07-01 08:30")
    assert out.loc[0, "station"] == "A"


def test_old_layout_is_supported():
    raw = pd.DataFrame({"start_date": ["2019-06-01 07:15:00"], "emplacement_pk_start": [6001]})
    out = normalize_trips(raw)
    assert out.loc[0, "station"] == "6001"
    assert out.loc[0, "start_time"] == pd.Timestamp("2019-06-01 07:15")


def test_unknown_layout_raises():
    with pytest.raises(ValueError):
        normalize_trips(pd.DataFrame({"foo": [1]}))


def test_zero_hours_are_filled():
    trips = pd.DataFrame({
        "station": ["A", "A", "B"],
        "start_time": pd.to_datetime(["2024-06-01 08:10", "2024-06-01 08:40", "2024-06-01 17:05"]),
    })
    hourly = hourly_station_counts(trips)
    a = hourly[hourly["station"] == "A"].set_index("hour")["departures"]
    assert a[pd.Timestamp("2024-06-01 08:00")] == 2
    assert a[pd.Timestamp("2024-06-01 09:00")] == 0
    assert hourly["departures"].sum() == 3


def test_sample_dataset_shape(sample_data_dir):
    df = pd.read_parquet(sample_data_dir / "processed" / "hourly_station_demand.parquet")
    assert df["station"].nunique() == 8
    assert df[["temperature", "precipitation", "wind_speed"]].notna().all().all()
    assert (df["departures"] >= 0).all()

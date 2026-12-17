import pandas as pd
import pytest

from velocast.validate import DataValidationError, validate, validate_file


@pytest.fixture
def good(sample_data_dir) -> pd.DataFrame:
    return pd.read_parquet(sample_data_dir / "processed" / "hourly_station_demand.parquet")


def test_sample_data_passes(good):
    report = validate(good)
    assert report.ok, report.errors
    assert report.stats["stations"] == 8


def test_missing_column_is_an_error(good):
    report = validate(good.drop(columns=["temperature"]))
    assert not report.ok
    assert "missing columns" in report.errors[0]


@pytest.mark.parametrize(
    "corrupt, message",
    [
        (lambda d: d.assign(departures=d["departures"] - 1000), "negative departure"),
        (lambda d: d.assign(temperature=d["temperature"].where(d.index > 10)), "null values"),
        (lambda d: d.assign(temperature=d["temperature"] + 100), "outside"),
        (lambda d: pd.concat([d, d.head(5)]), "duplicated"),
    ],
)
def test_corrupted_data_is_rejected(good, corrupt, message):
    report = validate(corrupt(good.copy()))
    assert not report.ok
    assert any(message in e for e in report.errors), report.errors


def test_stale_data_only_warns(good):
    report = validate(good, max_age_days=7, now=pd.Timestamp("2030-01-01"))
    assert report.ok
    assert any("days old" in w for w in report.warnings)


def test_volume_drop_warns(good):
    end = good["hour"].max()
    quiet = good.copy()
    last_week = quiet["hour"] > end - pd.Timedelta(days=7)
    quiet.loc[last_week, "departures"] = 0
    report = validate(quiet)
    assert any("volume" in w for w in report.warnings)


def test_validate_file_raises(tmp_path, good):
    path = tmp_path / "bad.parquet"
    good.assign(departures=-1).to_parquet(path)
    with pytest.raises(DataValidationError):
        validate_file(path)

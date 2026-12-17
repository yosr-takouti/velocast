import pytest

from velocast.cost import TRAFFIC, Traffic, after, before, idle_modes, load_inputs, report


@pytest.fixture(scope="module")
def inputs():
    return load_inputs()


@pytest.mark.parametrize("traffic", TRAFFIC, ids=lambda t: t.name.split(":")[0])
def test_after_is_never_more_expensive(inputs, traffic):
    prices, bench = inputs
    assert after(traffic, prices, bench).total <= before(traffic, prices, bench).total


def test_cost_per_prediction_falls_with_volume(inputs):
    prices, bench = inputs
    per_1k = [after(t, prices, bench).per_1k for t in TRAFFIC]
    assert per_1k == sorted(per_1k, reverse=True)


def test_before_grows_fixed_nodes_with_peak(inputs):
    prices, bench = inputs
    small = before(Traffic("s", 1_000, 1_000), prices, bench)
    large = before(Traffic("l", 50_000_000, 500_000_000), prices, bench)
    assert large.total > small.total


def test_spot_hours_follow_batch_volume(inputs):
    prices, bench = inputs
    few = after(Traffic("a", 0, 1_000_000), prices, bench)
    many = after(Traffic("b", 0, 1_000_000_000), prices, bench)
    spot = lambda d: next(v for k, v in d.items.items() if k.startswith("Spot"))  # noqa: E731
    assert spot(many) > spot(few)


def test_sleeping_costs_less_than_idling(inputs):
    modes = idle_modes(*inputs)
    assert 0 == modes["destroyed (make tf-destroy)"] < modes["asleep (make sleep)"] \
        < modes["running, no traffic"]


def test_report_renders(inputs):
    text = report(*inputs)
    assert "per 1k" in text and "asleep" in text

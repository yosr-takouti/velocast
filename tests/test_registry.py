import pytest

from velocast.registry import GatePolicy, check_gate, promote, rollback

POLICY = GatePolicy(min_improvement=0.01, max_baseline_ratio=0.9)


def test_gate_passes_when_better_than_champion_and_baseline():
    tags = {"holdout_rmse": "1.00", "baseline_rmse": "2.00", "champion_holdout_rmse": "1.10"}
    assert check_gate(tags, POLICY).passed


def test_gate_rejects_small_improvement():
    tags = {"holdout_rmse": "1.00", "baseline_rmse": "2.00", "champion_holdout_rmse": "1.005"}
    result = check_gate(tags, POLICY)
    assert not result.passed
    assert any("needs 1.0%" in r for r in result.reasons)


def test_gate_rejects_model_close_to_baseline():
    tags = {"holdout_rmse": "1.95", "baseline_rmse": "2.00"}
    assert not check_gate(tags, POLICY).passed


def test_gate_rejects_untagged_version():
    assert not check_gate({}, POLICY).passed


@pytest.fixture
def client_with_versions(trained_env):
    """Two extra versions of the trained model so aliases can be moved around."""
    import mlflow
    from mlflow import MlflowClient

    mlflow.set_tracking_uri(trained_env["MLFLOW_TRACKING_URI"])
    client = MlflowClient()
    name = "velocast-demand"
    champ = client.get_model_version_by_alias(name, "champion")
    extra = [
        client.create_model_version(name, source=champ.source, run_id=champ.run_id).version
        for _ in range(2)
    ]
    yield client, name, str(champ.version), [str(v) for v in extra]
    # put the original champion back for the other tests
    client.set_registered_model_alias(name, "champion", champ.version)


def test_promote_then_rollback(client_with_versions):
    client, name, original, (v2, _) = client_with_versions
    out = promote(client, name, v2, actor="test")
    assert out == {"changed": True, "champion": v2, "previous": original}
    aliases = client.get_registered_model(name).aliases
    assert aliases["champion"] == int(v2) and aliases["previous"] == int(original)
    assert client.get_model_version(name, v2).tags["promoted_by"] == "test"

    back = rollback(client, name, actor="test")
    assert back["champion"] == original
    assert client.get_registered_model(name).aliases["champion"] == int(original)


def test_promoting_the_champion_is_a_no_op(client_with_versions):
    client, name, original, _ = client_with_versions
    assert promote(client, name, original)["changed"] is False

from pathlib import Path

from harnessblog.config import CampaignConfig, build_specs, config_json


def test_default_matrix_remains_one_replicate_per_cell():
    root = Path(__file__).parents[1]
    specs = build_specs(root, CampaignConfig("test"))
    assert len(specs) == 24
    assert len({s.run_id for s in specs}) == 24
    assert {s.task for s in specs} == {"three-body", "heat-2d"}
    assert {s.run_id.rsplit("--", 1)[-1] for s in specs} == {"r1"}


def test_corrected_ouroboros_cohort_has_twenty_runs_and_pinned_gpu():
    root = Path(__file__).parents[1]
    specs = build_specs(root, CampaignConfig("test", harness="ouroboros", gpu="5", replicates=5))
    assert len(specs) == 20
    assert {s.harness for s in specs} == {"ouroboros"}
    assert {s.gpu for s in specs} == {"5"}


def test_shared_gpu_is_explicit_and_persisted_in_config_json():
    assert CampaignConfig("default").allow_shared_gpu is False
    payload = config_json(CampaignConfig("shared", allow_shared_gpu=True))
    assert '"allow_shared_gpu": true' in payload


def test_corrected_order_is_replicate_major_and_alternates_model_first():
    root = Path(__file__).parents[1]
    specs = build_specs(root, CampaignConfig("test", harness="ouroboros", replicates=2))
    observed = [(s.run_id.rsplit("--", 1)[-1], s.task, s.model) for s in specs]
    assert observed == [
        ("r1", "three-body", "openai/gpt-5.6-sol"),
        ("r1", "three-body", "moonshotai/kimi-k3"),
        ("r1", "heat-2d", "openai/gpt-5.6-sol"),
        ("r1", "heat-2d", "moonshotai/kimi-k3"),
        ("r2", "three-body", "moonshotai/kimi-k3"),
        ("r2", "three-body", "openai/gpt-5.6-sol"),
        ("r2", "heat-2d", "moonshotai/kimi-k3"),
        ("r2", "heat-2d", "openai/gpt-5.6-sol"),
    ]

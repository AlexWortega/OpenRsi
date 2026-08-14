import json
import shutil
import subprocess
from pathlib import Path

import pytest

from harnessblog import cli, orchestrator
from harnessblog.adapters import adapter_for
from harnessblog.config import CampaignConfig
from harnessblog.docker import ProcessOutput
from harnessblog.evaluate import EvaluationRun
from harnessblog.models import RunResult, RunSpec
from harnessblog.orchestrator import (
    Campaign,
    _direct_model_audit,
    _direct_task_usage,
    _scrub_persisted_secret,
)


def _spec(run_id: str = "three-body--ouroboros--gpt-5.6-sol--r1") -> RunSpec:
    return RunSpec(
        campaign_id="corrected",
        run_id=run_id,
        task="three-body",
        harness="ouroboros",
        model="openai/gpt-5.6-sol",
        seed=20260812,
        image="harnessblog/ouroboros:6.101.1",
        prompt_hash="abc",
        timeout_seconds=orchestrator._CORRECTED_AGENT_TIMEOUT_SECONDS,
        budget_usd=orchestrator._CORRECTED_PER_RUN_BUDGET_USD,
        gpu="3",
    )


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "bench"
    task = root / "tasks" / "three-body"
    task.mkdir(parents=True)
    (task / "prompt.md").write_text("build it", encoding="utf-8")
    (task / "config.json").write_text('{"seed":20260812}', encoding="utf-8")
    package = root / "harnessblog"
    package.mkdir()
    (package / "evaluate.py").write_text("# evaluator fixture\n", encoding="utf-8")
    (root / ".gitignore").write_text(".harnessblog/\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(
        [
            "git", "-C", str(root), "-c", "user.name=Harness Test",
            "-c", "user.email=harness@example.invalid", "commit", "-q", "-m", "fixture",
        ],
        check=True,
    )
    return root


def _campaign(root: Path, *, dry_run: bool = False) -> Campaign:
    return Campaign(
        root,
        CampaignConfig(
            campaign_id="corrected",
            harness="ouroboros",
            replicates=5,
            budget_usd=100.0,
            reserve_usd=10.0,
            per_run_budget_usd=orchestrator._CORRECTED_PER_RUN_BUDGET_USD,
            timeout_seconds=orchestrator._CORRECTED_AGENT_TIMEOUT_SECONDS,
        ),
        dry_run=dry_run,
    )


def _write_task_result(run_dir: Path, *, final: bool = True) -> None:
    path = run_dir / "home" / "ouroboros-task-result.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "status": "completed",
        "reason_code": "completed",
        "cost_usd": 0.75,
        "prompt_tokens": 123,
        "completion_tokens": 45,
        "cost_final": final,
        "outcome_axes": {
            "execution": {"status": "completed"},
            "objective": {"status": "pass"},
            "review": {"status": "advisory_pass", "run_count": 1},
        },
        "review_status": {"status": "advisory_pass", "run_count": 1},
        "task_contract": {
            "disabled_tools": adapter_for("ouroboros").disabled_tools(),  # type: ignore[attr-defined]
        },
        "cost_accounting_status": "final" if final else "partial",
        "cost_breakdown": {
            "accounted_upper_bound_usd": 1.25,
            "unknown_unmetered": 0 if final else 1,
            "non_final_rows": 0,
            "cost_final": final,
            "authority": "physical_attempt_ledger",
        },
    }), encoding="utf-8")


def _write_attestation(run_dir: Path, spec: RunSpec) -> None:
    path = run_dir / "home" / "ouroboros-applied-attestation.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "health": {"version": orchestrator._OUROBOROS_VERSION},
        "state": {
            # Exact current runtime behavior for a fresh detached local-dev
            # data root: provenance is attested by the source tuple instead.
            "sha": "",
            "branch": "HEAD",
            "supervisor_ready": True,
            "workers_total": 1,
            "workers_alive": 1,
        },
        "source": {
            "sha": orchestrator._OUROBOROS_SHA,
            "tree": orchestrator._OUROBOROS_TREE,
            "describe": orchestrator._OUROBOROS_DESCRIBE,
        },
        "resolved": adapter_for("ouroboros").resolved_contract(spec),  # type: ignore[attr-defined]
    }), encoding="utf-8")


def _write_model_audit_inputs(run_dir: Path, model: str) -> None:
    data = run_dir / "home" / "Ouroboros" / "data"
    ledger = data / "state" / "usage_attempts.jsonl"
    events = data / "logs" / "events.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    events.parent.mkdir(parents=True, exist_ok=True)
    base = {
        "kind": "attempt",
        "attempt_id": "attempt-1",
        "model": model,
        "provider": "openrouter",
        "category": "task",
        "source": "loop",
    }
    rows = [
        {**base, "seq": 1, "state": "reserved"},
        {**base, "seq": 2, "state": "dispatched"},
        {
            **base,
            "seq": 3,
            "state": "settled",
            "prompt_tokens": 123,
            "completion_tokens": 45,
        },
    ]
    ledger.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    events.write_text(json.dumps({
        "type": "llm_usage",
        "model": model,
        "provider": "openrouter",
        "source": "loop",
        "prompt_tokens": 123,
        "completion_tokens": 45,
    }) + "\n", encoding="utf-8")


def test_direct_task_usage_reads_exact_top_level_contract(tmp_path: Path):
    _write_task_result(tmp_path)
    usage = _direct_task_usage(tmp_path, 4.5)
    assert usage["root_cost_usd"] == 0.75
    assert usage["cost_usd"] == 1.25
    assert usage["budget_exposure_usd"] == 1.25
    assert usage["prompt_tokens"] == 123
    assert usage["cost_final"] is True
    assert usage["task_result_status"] == "completed"
    assert usage["task_reason_code"] == "completed"
    assert usage["task_review_status"] == "advisory_pass"
    assert usage["task_review_run_count"] == 1
    assert usage["task_disabled_tools"] == adapter_for("ouroboros").disabled_tools()  # type: ignore[attr-defined]

    _write_task_result(tmp_path, final=False)
    non_final = _direct_task_usage(tmp_path, 4.5)
    assert non_final["cost_usd"] == 1.25
    assert non_final["budget_exposure_usd"] == 4.5
    assert non_final["cost_final"] is False
    assert non_final["cost_accounting_status"] == "non_final_or_unknown"

    payload = json.loads((tmp_path / "home" / "ouroboros-task-result.json").read_text())
    payload["cost_breakdown"]["accounted_upper_bound_usd"] = 6.25
    (tmp_path / "home" / "ouroboros-task-result.json").write_text(json.dumps(payload))
    over_cap = _direct_task_usage(tmp_path, 4.5)
    assert over_cap["cost_usd"] == 6.25
    assert over_cap["budget_exposure_usd"] == 6.25
    assert over_cap["cost_final"] is False

    _write_task_result(tmp_path, final=False)
    payload = json.loads((tmp_path / "home" / "ouroboros-task-result.json").read_text())
    payload.pop("cost_breakdown")
    (tmp_path / "home" / "ouroboros-task-result.json").write_text(json.dumps(payload))
    missing = _direct_task_usage(tmp_path, 4.5)
    assert missing["budget_exposure_usd"] == 4.5
    assert missing["cost_final"] is False

    _write_task_result(tmp_path, final=True)
    payload = json.loads((tmp_path / "home" / "ouroboros-task-result.json").read_text())
    payload["cost_with_children_partial"] = True
    (tmp_path / "home" / "ouroboros-task-result.json").write_text(json.dumps(payload))
    partial = _direct_task_usage(tmp_path, 4.5)
    assert partial["budget_exposure_usd"] == 4.5
    assert partial["cost_final"] is False


def test_direct_task_usage_prefers_post_task_durable_finality(tmp_path: Path):
    task_id = "71f2ad1868e744fb"
    _write_task_result(tmp_path, final=True)
    cli_path = tmp_path / "home" / "ouroboros-task-result.json"
    cli_payload = json.loads(cli_path.read_text(encoding="utf-8"))
    cli_payload.update({
        "task_id": task_id,
        "cost_usd": 1.79,
        "prompt_tokens": 499_359,
        "completion_tokens": 10_573,
        "cost_final": False,
        "cost_with_children_partial": True,
    })
    cli_payload["cost_breakdown"].update({
        "accounted_upper_bound_usd": 2.6849,
        "cost_final": True,
        "unknown_unmetered": 0,
        "non_final_rows": 0,
    })
    cli_path.write_text(json.dumps(cli_payload), encoding="utf-8")

    durable_path = (
        tmp_path / "home" / "Ouroboros" / "data" / "task_results" / f"{task_id}.json"
    )
    durable_path.parent.mkdir(parents=True)
    durable_payload = dict(cli_payload)
    durable_payload.pop("cost_breakdown")
    durable_payload.update({
        "cost_usd": 1.862329,
        "prompt_tokens": 504_648,
        "completion_tokens": 11_867,
        "cost_final": True,
        "cost_with_children_partial": False,
        "accounted_upper_bound_usd_with_children": 2.6849,
        "unknown_unmetered": 0,
        "non_final_rows": 0,
        "root_phase_checkpoint": {"post_task_synthesis": "completed"},
    })
    durable_path.write_text(json.dumps(durable_payload), encoding="utf-8")

    usage = _direct_task_usage(tmp_path, 4.5)
    assert usage["root_cost_usd"] == 1.862329
    assert usage["cost_usd"] == 2.6849
    assert usage["budget_exposure_usd"] == 2.6849
    assert usage["prompt_tokens"] == 504_648
    assert usage["completion_tokens"] == 11_867
    assert usage["cost_final"] is True
    assert usage["cost_accounting_status"] == "final"


def test_direct_task_usage_rejects_incomplete_durable_finality(tmp_path: Path):
    base = tmp_path / "base"
    task_id = "task.finality-1"
    _write_task_result(base, final=True)
    cli_path = base / "home" / "ouroboros-task-result.json"
    cli_payload = json.loads(cli_path.read_text(encoding="utf-8"))
    cli_payload["task_id"] = task_id
    cli_path.write_text(json.dumps(cli_payload), encoding="utf-8")
    durable_payload = dict(cli_payload)
    durable_payload.pop("cost_breakdown")
    durable_payload.update({
        "cost_final": True,
        "cost_with_children_partial": False,
        "accounted_upper_bound_usd_with_children": 1.25,
        "unknown_unmetered": 0,
        "non_final_rows": 0,
        "root_phase_checkpoint": {"post_task_synthesis": "completed"},
    })

    mutations = {
        "missing-total": lambda value: value.pop("accounted_upper_bound_usd_with_children"),
        "malformed-total": lambda value: value.__setitem__(
            "accounted_upper_bound_usd_with_children", "unknown"
        ),
        "partial": lambda value: value.__setitem__("cost_with_children_partial", True),
        "unknown": lambda value: value.__setitem__("unknown_unmetered", 1),
        "non-final-row": lambda value: value.__setitem__("non_final_rows", 1),
        "unfinished-checkpoint": lambda value: value.__setitem__(
            "root_phase_checkpoint", {"post_task_synthesis": "pending"}
        ),
        "mismatched-total": lambda value: value.__setitem__(
            "accounted_upper_bound_usd_with_children", 1.5
        ),
    }
    for name, mutate in mutations.items():
        run_dir = tmp_path / name
        shutil.copytree(base, run_dir)
        candidate = dict(durable_payload)
        candidate["root_phase_checkpoint"] = dict(durable_payload["root_phase_checkpoint"])
        mutate(candidate)
        durable_path = (
            run_dir / "home" / "Ouroboros" / "data" / "task_results" / f"{task_id}.json"
        )
        durable_path.parent.mkdir(parents=True)
        durable_path.write_text(json.dumps(candidate), encoding="utf-8")

        usage = _direct_task_usage(run_dir, 4.5)
        assert usage["cost_final"] is False, name
        assert usage["budget_exposure_usd"] == 4.5, name
        assert usage["cost_accounting_status"] in {
            "invalid_durable_finality",
            "mismatched_final_cost_views",
        }, name


def test_direct_task_usage_does_not_follow_durable_symlink(tmp_path: Path):
    task_id = "task.symlink-1"
    _write_task_result(tmp_path, final=True)
    cli_path = tmp_path / "home" / "ouroboros-task-result.json"
    cli_payload = json.loads(cli_path.read_text(encoding="utf-8"))
    cli_payload["task_id"] = task_id
    cli_path.write_text(json.dumps(cli_payload), encoding="utf-8")
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"task_id": task_id, "cost_final": True}), encoding="utf-8")
    durable_path = (
        tmp_path / "home" / "Ouroboros" / "data" / "task_results" / f"{task_id}.json"
    )
    durable_path.parent.mkdir(parents=True)
    durable_path.symlink_to(outside)

    usage = _direct_task_usage(tmp_path, 4.5)
    assert usage["cost_final"] is False
    assert usage["budget_exposure_usd"] == 4.5
    assert usage["cost_accounting_status"] == "invalid_durable_task_result"


def test_direct_task_usage_uses_canonical_task_id_contract(tmp_path: Path):
    _write_task_result(tmp_path, final=True)
    path = tmp_path / "home" / "ouroboros-task-result.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["task_id"] = "valid.task-id_1"
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert _direct_task_usage(tmp_path, 4.5)["cost_final"] is True

    for invalid in ("_leading", "-leading", ".leading", " trailing", []):
        payload["task_id"] = invalid
        path.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(RuntimeError, match="invalid task id"):
            _direct_task_usage(tmp_path, 4.5)


def test_direct_model_audit_uses_physical_ledger_and_rejects_cross_arm(tmp_path: Path):
    expected = "openai/gpt-5.6-sol"
    _write_model_audit_inputs(tmp_path, expected)
    audit = _direct_model_audit(tmp_path, expected)
    assert audit["physical_attempts"] == 1
    assert audit["settled_prompt_tokens"] == 123
    assert audit["upstream_served_model_verified"] is False

    ledger = tmp_path / "home" / "Ouroboros" / "data" / "state" / "usage_attempts.jsonl"
    rows = [json.loads(line) for line in ledger.read_text().splitlines()]
    rows[-1]["model"] = "moonshotai/kimi-k3"
    ledger.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    with pytest.raises(RuntimeError, match="cross-arm"):
        _direct_model_audit(tmp_path, expected)


def test_direct_model_audit_records_terminal_unresolved_and_rejects_unknown_event_attempt(tmp_path: Path):
    expected = "openai/gpt-5.6-sol"
    _write_model_audit_inputs(tmp_path, expected)
    data = tmp_path / "home" / "Ouroboros" / "data"
    ledger = data / "state" / "usage_attempts.jsonl"
    rows = [json.loads(line) for line in ledger.read_text().splitlines()]
    unresolved = {
        **rows[0],
        "attempt_id": "attempt-2",
        "source": "agent.task",
    }
    rows.extend([
        {**unresolved, "seq": 4, "state": "reserved"},
        {**unresolved, "seq": 5, "state": "dispatched"},
        {**unresolved, "seq": 6, "state": "unresolved"},
    ])
    ledger.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    audit = _direct_model_audit(tmp_path, expected)
    assert audit["settled_attempts"] == 1
    assert audit["unresolved_attempts"] == 1

    _write_model_audit_inputs(tmp_path, expected)
    events = data / "logs" / "events.jsonl"
    event = json.loads(events.read_text())
    event["ledger_attempt_ids"] = ["not-in-ledger"]
    events.write_text(json.dumps(event) + "\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="unknown physical attempt"):
        _direct_model_audit(tmp_path, expected)


def test_nonfinal_usage_keeps_independent_score_and_charges_full_cap(
    tmp_path: Path, monkeypatch
):
    root = _root(tmp_path)
    spec = _spec()
    campaign = _campaign(root)
    monkeypatch.setattr(orchestrator, "build_specs", lambda *args: [spec])
    monkeypatch.setattr(orchestrator, "_resolve_image_digest", lambda image: "sha256:image")
    monkeypatch.setattr(
        orchestrator,
        "openrouter_account_snapshot",
        lambda key: {
            "effective_remaining_usd": 100.0,
            "key_usage_usd": 1.0,
            "account_total_usage_usd": 2.0,
        },
    )
    monkeypatch.setattr(
        orchestrator,
        "gpu_admission_snapshot",
        lambda selector: {"gpu_uuid": "GPU-free", "compute_processes": [], "allowed": True},
    )
    monkeypatch.setattr(
        Campaign,
        "_run_one",
        lambda self, item, *, direct_key: RunResult(
            item.run_id,
            "finished",
            0,
            score=100,
            passed=True,
            usage={
                "cost_usd": 1.25,
                "budget_exposure_usd": item.budget_usd,
                "prompt_tokens": 123,
                "completion_tokens": 45,
                "cost_final": False,
                "cost_accounting_status": "non_final_or_unknown",
                "task_result_status": "completed",
                "task_execution_status": "ok",
            },
            hard_gates={
                "numerical": True,
                "cuda": True,
                "reproducibility": True,
                "artifacts": True,
            },
        ),
    )
    monkeypatch.setenv("DOCKER_HOST", orchestrator._CORRECTED_DOCKER_HOST)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-unit-test-secret")
    monkeypatch.delenv("OPENROUTER_PROXY_URL", raising=False)
    monkeypatch.delenv("RUN_PROXY_TOKEN", raising=False)

    state = campaign.run(max_new_runs=1)
    result = state["results"][spec.run_id]
    assert result["status"] == "finished"
    assert result["passed"] is True
    assert result["score"] == 100
    assert result["metrics"]["cost_accounting_conservative"] is True
    assert result["usage"]["budget_exposure_usd"] == spec.budget_usd
    reservation = json.loads(campaign.reservations_file.read_text())
    assert reservation["settled_exposure_usd"] == spec.budget_usd


def test_low_nonfinal_exposure_is_raised_to_full_cap_across_resume(
    tmp_path: Path, monkeypatch
):
    root = _root(tmp_path)
    spec = _spec()
    campaign = _campaign(root)
    monkeypatch.setattr(orchestrator, "build_specs", lambda *args: [spec])
    monkeypatch.setattr(orchestrator, "_resolve_image_digest", lambda image: "sha256:image")
    monkeypatch.setattr(
        orchestrator,
        "openrouter_account_snapshot",
        lambda key: {
            "effective_remaining_usd": 100.0,
            "key_usage_usd": 1.0,
            "account_total_usage_usd": 2.0,
        },
    )
    monkeypatch.setattr(
        orchestrator,
        "gpu_admission_snapshot",
        lambda selector: {"gpu_uuid": "GPU-free", "compute_processes": [], "allowed": True},
    )
    monkeypatch.setattr(
        Campaign,
        "_run_one",
        lambda self, item, *, direct_key: RunResult(
            item.run_id,
            "finished",
            0,
            score=100,
            passed=True,
            usage={
                "cost_usd": 1.25,
                "budget_exposure_usd": 1.25,
                "prompt_tokens": 123,
                "completion_tokens": 45,
                "cost_final": False,
                "task_result_status": "completed",
                "task_execution_status": "ok",
            },
        ),
    )
    monkeypatch.setenv("DOCKER_HOST", orchestrator._CORRECTED_DOCKER_HOST)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-unit-test-secret")
    monkeypatch.delenv("OPENROUTER_PROXY_URL", raising=False)
    monkeypatch.delenv("RUN_PROXY_TOKEN", raising=False)

    with pytest.raises(RuntimeError, match="non-final; full cell cap charged once"):
        campaign.run(max_new_runs=1)
    saved = json.loads(campaign.state_file.read_text())
    result = saved["results"][spec.run_id]
    assert result["status"] == "failed"
    assert result["usage"]["budget_exposure_usd"] == spec.budget_usd
    reservation = json.loads(campaign.reservations_file.read_text())
    assert reservation["settled_exposure_usd"] == spec.budget_usd

    resumed = _campaign(root)
    assert resumed.ledger.spent == spec.budget_usd


def test_resume_budget_reader_never_hides_known_cost_above_saved_exposure(tmp_path: Path):
    root = _root(tmp_path)
    first = _campaign(root)
    first.state_file.write_text(json.dumps({
        "campaign_id": first.config.campaign_id,
        "created_at": "2026-08-14T00:00:00+00:00",
        "results": {
            "infra-cell": {
                "usage": {
                    "budget_exposure_usd": 4.5,
                    "cost_usd": 6.25,
                    "cost_final": False,
                }
            }
        },
    }), encoding="utf-8")

    resumed = _campaign(root)
    assert resumed.ledger.spent == 6.25


def test_direct_model_audit_rejects_truncated_or_symlinked_ledger(tmp_path: Path):
    expected = "openai/gpt-5.6-sol"
    _write_model_audit_inputs(tmp_path, expected)
    ledger = tmp_path / "home" / "Ouroboros" / "data" / "state" / "usage_attempts.jsonl"
    ledger.write_bytes(ledger.read_bytes().rstrip(b"\n"))
    with pytest.raises(RuntimeError, match="truncated"):
        _direct_model_audit(tmp_path, expected)

    outside = tmp_path / "outside.jsonl"
    outside.write_text('{}\n', encoding="utf-8")
    ledger.unlink()
    ledger.symlink_to(outside)
    with pytest.raises(RuntimeError, match="symlink|regular file"):
        _direct_model_audit(tmp_path, expected)


def test_persisted_direct_key_is_redacted_and_quarantines_cell(tmp_path: Path):
    secret = "sk-or-v1-unit-test-secret"
    artifact = tmp_path / "workspace" / "accidental.txt"
    artifact.parent.mkdir(parents=True)
    artifact.write_text(f"prefix {secret} suffix", encoding="utf-8")
    with pytest.raises(RuntimeError, match="persisted"):
        _scrub_persisted_secret(tmp_path, secret)
    assert secret not in artifact.read_text(encoding="utf-8")
    report = json.loads((tmp_path / "credential_scan.json").read_text())
    assert report["exact_secret_findings"][0]["path"] == "workspace/accidental.txt"
    assert report["scan_errors"] == []


def test_direct_key_scan_succeeds_when_all_artifacts_are_readable(tmp_path: Path):
    artifact = tmp_path / "workspace" / "ordinary.txt"
    artifact.parent.mkdir(parents=True)
    artifact.write_text("ordinary benchmark evidence", encoding="utf-8")

    report = _scrub_persisted_secret(tmp_path, "sk-or-v1-unit-test-secret")

    assert report["exact_secret_findings"] == []
    assert report["scan_errors"] == []


def test_direct_key_scan_quarantines_unreadable_artifact(
    tmp_path: Path, monkeypatch
):
    artifact = tmp_path / "workspace" / "unreadable.bin"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"owner-only benchmark evidence")
    real_open = orchestrator.os.open

    def deny_artifact(path, flags, *args, **kwargs):
        if Path(path) == artifact:
            raise PermissionError("synthetic unreadable artifact")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(orchestrator.os, "open", deny_artifact)
    with pytest.raises(RuntimeError, match="uninspectable artifact path"):
        _scrub_persisted_secret(tmp_path, "sk-or-v1-unit-test-secret")

    report = json.loads((tmp_path / "credential_scan.json").read_text())
    assert report["exact_secret_findings"] == []
    assert report["scan_errors"] == [{
        "error_type": "PermissionError",
        "path": "workspace/unreadable.bin",
        "stage": "open",
    }]


def test_run_one_passes_workspace_receipts_and_scrubs_key(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("TRACEHOUSE_API_KEY", raising=False)
    root = _root(tmp_path)
    campaign = _campaign(root)
    spec = _spec()
    run_dir = campaign.paths.run(spec.campaign_id, spec.run_id)
    _write_task_result(run_dir)
    _write_attestation(run_dir, spec)
    _write_model_audit_inputs(run_dir, spec.model)

    monkeypatch.setattr(
        orchestrator,
        "execute",
        lambda *args, **kwargs: ProcessOutput(0, "", "", {}, 10, 20),
    )
    receipts = None

    def fake_candidates(self, item, path):
        nonlocal receipts
        output_1 = path / "workspace" / ".harnessblog-evaluator" / "run-1"
        output_2 = path / "workspace" / ".harnessblog-evaluator" / "run-2"
        output_1.mkdir(parents=True)
        output_2.mkdir(parents=True)
        receipts = (
            EvaluationRun(output_1, 0, 11, 12, True, "container=one", {}),
            EvaluationRun(output_2, 0, 13, 14, True, "container=two", {}),
        )
        return receipts

    monkeypatch.setattr(Campaign, "_run_candidate_twice", fake_candidates)
    observed = {}

    def fake_evaluate(run_id, workspace, exit_code, gpu_evidence, *, evaluator_runs):
        observed["workspace"] = workspace
        observed["receipts"] = evaluator_runs
        return RunResult(run_id, "finished", exit_code)

    monkeypatch.setattr(orchestrator, "evaluate", fake_evaluate)
    result = campaign._run_one(spec, direct_key="sk-or-v1-unit-test-secret")

    assert observed["workspace"] == run_dir / "workspace"
    assert observed["receipts"] == receipts
    assert result.usage["cost_usd"] == 1.25
    assert result.metrics["ouroboros_task_status"] == "completed"
    assert result.metrics["ouroboros_reason_code"] == "completed"
    assert result.metrics["ouroboros_review_status"] == "advisory_pass"
    assert result.metrics["model_audit_unresolved_attempts"] == 0
    assert (run_dir / "source_prompt.md").read_text() == "build it"
    effective_prompt = (run_dir / "prompt.md").read_text()
    assert effective_prompt.endswith("\n\nbuild it")
    trace_before = (run_dir / "spool" / "trace.jsonl").read_text()
    assert '"record":"result"' not in trace_before
    assert "effective_prompt_sha256" in trace_before
    campaign._finalize_pending_trace(spec, result)
    assert '"record":"result"' in (run_dir / "spool" / "trace.jsonl").read_text()
    settings_path = adapter_for("ouroboros").settings_path(run_dir)  # type: ignore[attr-defined]
    assert json.loads(settings_path.read_text())["OPENROUTER_API_KEY"] == ""
    assert "unit-test-secret" not in settings_path.read_text()
    credential_scan = json.loads((run_dir / "credential_scan.json").read_text())
    assert credential_scan["exact_secret_findings"] == []
    assert credential_scan["scan_errors"] == []


def test_run_one_scrubs_key_when_execution_raises(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("TRACEHOUSE_API_KEY", raising=False)
    root = _root(tmp_path)
    campaign = _campaign(root)
    spec = _spec()
    run_dir = campaign.paths.run(spec.campaign_id, spec.run_id)

    def fail_execute(*args, **kwargs):
        leaked = run_dir / "workspace" / "accidental-key-copy.txt"
        leaked.write_text("sk-or-v1-unit-test-secret", encoding="utf-8")
        raise RuntimeError("synthetic container failure")

    monkeypatch.setattr(orchestrator, "execute", fail_execute)
    with pytest.raises(RuntimeError, match="credential scan quarantined"):
        campaign._run_one(spec, direct_key="sk-or-v1-unit-test-secret")
    settings_path = adapter_for("ouroboros").settings_path(run_dir)  # type: ignore[attr-defined]
    assert json.loads(settings_path.read_text())["OPENROUTER_API_KEY"] == ""
    leaked = run_dir / "workspace" / "accidental-key-copy.txt"
    assert "unit-test-secret" not in leaked.read_text(encoding="utf-8")
    credential_scan = json.loads((run_dir / "credential_scan.json").read_text())
    assert credential_scan["exact_secret_findings"][0]["path"] == (
        "workspace/accidental-key-copy.txt"
    )
    assert credential_scan["scan_errors"] == []


def test_existing_workspace_is_never_deleted_and_stale_key_is_scrubbed(tmp_path: Path):
    root = _root(tmp_path)
    campaign = _campaign(root)
    spec = _spec()
    run_dir = campaign.paths.run(spec.campaign_id, spec.run_id)
    marker = run_dir / "workspace" / "evidence.txt"
    marker.parent.mkdir(parents=True)
    marker.write_text("keep", encoding="utf-8")
    adapter = adapter_for("ouroboros")
    settings_path = adapter.prepare_run(spec, run_dir, "sk-or-v1-stale-secret")  # type: ignore[attr-defined]

    with pytest.raises(RuntimeError, match="refusing to overwrite"):
        campaign._run_one(spec, direct_key="unused")
    assert marker.read_text() == "keep"
    assert json.loads(settings_path.read_text())["OPENROUTER_API_KEY"] == ""


def test_candidate_receipts_are_distinct_bound_and_append_only(tmp_path: Path, monkeypatch):
    root = _root(tmp_path)
    campaign = _campaign(root)
    spec = _spec()
    run_dir = campaign.paths.run(spec.campaign_id, spec.run_id)
    (run_dir / "workspace").mkdir(parents=True)
    (run_dir / "config.json").write_text('{"seed":20260812}', encoding="utf-8")
    calls = []

    def fake_execute(command, timeout, **kwargs):
        calls.append((command, timeout, kwargs))
        index = len(calls)
        return ProcessOutput(
            0,
            "",
            "",
            {
                "container_id": f"container-{index}",
                "container_name": kwargs["container_name"],
                "gpu_uuid": "GPU-exact",
                "candidate_cuda_verified": True,
                "observed_candidate_processes": [{"pid": 100 + index, "peak_memory_mib": 64}],
                "peak_candidate_process_memory_mib": 64,
            },
            100 * index,
            100 * index + 50,
        )

    monkeypatch.setattr(orchestrator, "execute", fake_execute)
    # The candidate-directory binding is owned by the parallel Docker/evaluator
    # patch; this test isolates the orchestrator's two-receipt contract.
    monkeypatch.setattr(
        orchestrator,
        "candidate_command",
        lambda *args, **kwargs: ["docker", "run", "--network", "none"],
    )
    first, second = campaign._run_candidate_twice(spec, run_dir)
    assert first.output_dir != second.output_dir
    assert first.output_dir.parent == run_dir / "evaluator"
    assert second.output_dir.parent == run_dir / "evaluator"
    assert first.candidate_binding != second.candidate_binding
    assert first.candidate_binding.startswith("container=container-1;gpu=GPU-exact")
    assert first.authoritative_config_sha256
    assert first.authoritative_config_sha256 == second.authoritative_config_sha256
    assert all(
        timeout == orchestrator._EVALUATOR_RUN_TIMEOUT_SECONDS
        for _, timeout, _ in calls
    )
    assert all(kwargs["poll_interval"] == 0.02 for _, _, kwargs in calls)
    assert calls[0][2]["container_name"] != calls[1][2]["container_name"]
    assert all("--network none" in " ".join(command) for command, _, _ in calls)

    marker = first.output_dir / "receipt-marker"
    marker.write_text("keep", encoding="utf-8")
    with pytest.raises(RuntimeError, match="refusing to overwrite"):
        campaign._run_candidate_twice(spec, run_dir)
    assert marker.read_text() == "keep"


def test_direct_campaign_bypasses_proxy_and_settles_reservation(tmp_path: Path, monkeypatch):
    root = _root(tmp_path)
    campaign = _campaign(root)
    spec = _spec()
    monkeypatch.setattr(orchestrator, "build_specs", lambda *args: [spec])
    monkeypatch.setattr(orchestrator, "_resolve_image_digest", lambda image: "sha256:image")
    monkeypatch.setattr(
        orchestrator,
        "OpenRouterProxy",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("proxy must not be constructed")),
    )
    monkeypatch.setattr(
        orchestrator,
        "openrouter_account_snapshot",
        lambda key: {
            "effective_remaining_usd": 100.0,
            "key_usage_usd": 1.0,
            "account_total_usage_usd": 2.0,
        },
    )
    monkeypatch.delenv("OPENROUTER_PROXY_URL", raising=False)
    monkeypatch.delenv("RUN_PROXY_TOKEN", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-unit-test-secret")
    monkeypatch.setenv("DOCKER_HOST", orchestrator._CORRECTED_DOCKER_HOST)
    monkeypatch.setattr(
        orchestrator,
        "gpu_admission_snapshot",
        lambda selector: {
            "gpu_selector": selector,
            "gpu_uuid": "GPU-free",
            "compute_processes": [],
            "allowed": True,
        },
    )

    finalized = []

    class RecordingSink:
        def finish(self, result):
            finalized.append((result.run_id, result.status))

    def fake_run_one(self, item, *, direct_key):
        assert direct_key == "sk-or-v1-unit-test-secret"
        reservation = json.loads(self.reservations_file.read_text())
        assert reservation["current_run_id"] == item.run_id
        assert reservation["reserved_usd"] == spec.budget_usd
        self._pending_sinks[item.run_id] = RecordingSink()
        return RunResult(
            item.run_id,
            "finished",
            0,
            usage={
                "cost_usd": 1.25,
                "budget_exposure_usd": 1.25,
                "prompt_tokens": 10,
                "cost_final": True,
                "task_result_status": "completed",
            },
        )

    monkeypatch.setattr(Campaign, "_run_one", fake_run_one)
    state = campaign.run()
    assert state["results"][spec.run_id]["status"] == "finished"
    reservation = json.loads(campaign.reservations_file.read_text())
    assert reservation["reserved_usd"] == 0.0
    assert reservation["unresolved_usd"] == 0.0
    assert reservation["current_run_id"] == ""
    assert reservation["settled_exposure_usd"] == 1.25
    assert finalized == [(spec.run_id, "finished")]
    manifest = json.loads((campaign.dir / "manifest.json").read_text())
    assert manifest[0]["container_names"]["agent"].startswith("razzh-harnessblog-agent-")


def test_attempt_exception_is_reserved_and_resume_never_retries(tmp_path: Path, monkeypatch):
    root = _root(tmp_path)
    config = CampaignConfig(
        campaign_id="corrected",
        harness="ouroboros",
        replicates=5,
        budget_usd=100.0,
        reserve_usd=10.0,
        per_run_budget_usd=orchestrator._CORRECTED_PER_RUN_BUDGET_USD,
        timeout_seconds=orchestrator._CORRECTED_AGENT_TIMEOUT_SECONDS,
    )
    spec = _spec()
    monkeypatch.setattr(orchestrator, "build_specs", lambda *args: [spec])
    monkeypatch.setattr(orchestrator, "_resolve_image_digest", lambda image: "sha256:image")
    monkeypatch.setattr(
        orchestrator,
        "openrouter_account_snapshot",
        lambda key: {
            "effective_remaining_usd": 100.0,
            "key_usage_usd": 1.0,
            "account_total_usage_usd": 2.0,
        },
    )
    monkeypatch.delenv("OPENROUTER_PROXY_URL", raising=False)
    monkeypatch.delenv("RUN_PROXY_TOKEN", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-unit-test-secret")
    monkeypatch.setenv("DOCKER_HOST", orchestrator._CORRECTED_DOCKER_HOST)
    monkeypatch.setattr(
        orchestrator,
        "gpu_admission_snapshot",
        lambda selector: {
            "gpu_selector": selector,
            "gpu_uuid": "GPU-free",
            "compute_processes": [],
            "allowed": True,
        },
    )
    attempts = []

    def fail_once(self, item, *, direct_key):
        attempts.append(item.run_id)
        raise RuntimeError("synthetic attempt crash")

    monkeypatch.setattr(Campaign, "_run_one", fail_once)
    campaign = Campaign(root, config)
    with pytest.raises(RuntimeError, match="synthetic attempt crash"):
        campaign.run()
    assert attempts == [spec.run_id]
    reservation = json.loads(campaign.reservations_file.read_text())
    assert reservation["reserved_usd"] == 0.0
    assert reservation["unresolved_usd"] == 0.0
    assert reservation["current_run_id"] == ""
    saved = json.loads(campaign.state_file.read_text())
    assert saved["results"][spec.run_id]["usage"]["budget_exposure_usd"] == spec.budget_usd
    assert reservation["settled_exposure_usd"] == spec.budget_usd

    monkeypatch.setattr(
        Campaign,
        "_run_one",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("resume retried an existing run id")),
    )
    resumed = Campaign(root, config).run()
    assert resumed["results"][spec.run_id]["status"] == "failed"
    assert attempts == [spec.run_id]


def test_direct_campaign_requires_exact_rootless_docker_host(tmp_path: Path, monkeypatch):
    root = _root(tmp_path)
    spec = _spec()
    monkeypatch.setattr(orchestrator, "build_specs", lambda *args: [spec])
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    with pytest.raises(RuntimeError, match="requires DOCKER_HOST"):
        _campaign(root).run()


@pytest.mark.parametrize(
    ("budget_usd", "per_run_budget_usd", "message"),
    [
        (1000.01, orchestrator._CORRECTED_PER_RUN_BUDGET_USD, "owner \\$1000 ceiling"),
        (1000.0, 4.5, "owner-approved \\$50 cap"),
    ],
)
def test_direct_campaign_requires_owner_approved_budget_contract(
    tmp_path: Path,
    monkeypatch,
    budget_usd: float,
    per_run_budget_usd: float,
    message: str,
):
    root = _root(tmp_path)
    spec = _spec()
    monkeypatch.setattr(orchestrator, "build_specs", lambda *args: [spec])
    campaign = Campaign(
        root,
        CampaignConfig(
            campaign_id="corrected",
            harness="ouroboros",
            replicates=5,
            budget_usd=budget_usd,
            reserve_usd=0.0,
            per_run_budget_usd=per_run_budget_usd,
            timeout_seconds=orchestrator._CORRECTED_AGENT_TIMEOUT_SECONDS,
        ),
    )
    with pytest.raises(RuntimeError, match=message):
        campaign.run()


def test_busy_selected_gpu_stops_before_dispatch_or_capability_result(tmp_path: Path, monkeypatch):
    root = _root(tmp_path)
    campaign = _campaign(root)
    spec = _spec()
    monkeypatch.setattr(orchestrator, "build_specs", lambda *args: [spec])
    monkeypatch.setattr(orchestrator, "_resolve_image_digest", lambda image: "sha256:image")
    monkeypatch.setattr(
        orchestrator,
        "openrouter_account_snapshot",
        lambda key: {
            "effective_remaining_usd": 100.0,
            "key_usage_usd": 1.0,
            "account_total_usage_usd": 2.0,
        },
    )
    monkeypatch.setattr(
        orchestrator,
        "gpu_admission_snapshot",
        lambda selector: {
            "gpu_selector": selector,
            "gpu_uuid": "GPU-busy",
            "compute_processes": [{"pid": 999, "process_name": "other", "used_memory_mib": 1024}],
            "allowed": False,
        },
    )
    monkeypatch.setattr(
        Campaign,
        "_run_one",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("busy GPU was dispatched")),
    )
    monkeypatch.setenv("DOCKER_HOST", orchestrator._CORRECTED_DOCKER_HOST)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-unit-test-secret")
    monkeypatch.delenv("OPENROUTER_PROXY_URL", raising=False)
    monkeypatch.delenv("RUN_PROXY_TOKEN", raising=False)

    with pytest.raises(RuntimeError, match="active compute processes"):
        campaign.run()
    assert campaign.state["results"] == {}
    reservation = json.loads(campaign.reservations_file.read_text())
    assert reservation["reserved_usd"] == 0.0
    assert reservation["current_run_id"] == ""
    run_dir = campaign.paths.run(spec.campaign_id, spec.run_id)
    assert not (run_dir / "workspace").exists()
    admission = json.loads((run_dir / "gpu_admission.json").read_text())
    assert admission["allowed"] is False
    assert admission["dispatch_allowed"] is False
    assert admission["owner_override_applied"] is False
    assert admission["admission_policy"] == "exclusive_gpu_required"


def test_owner_authorized_shared_gpu_preserves_evidence_and_dispatches(tmp_path: Path, monkeypatch):
    root = _root(tmp_path)
    config = CampaignConfig(
        campaign_id="corrected",
        harness="ouroboros",
        replicates=5,
        budget_usd=100.0,
        reserve_usd=10.0,
        per_run_budget_usd=orchestrator._CORRECTED_PER_RUN_BUDGET_USD,
        timeout_seconds=orchestrator._CORRECTED_AGENT_TIMEOUT_SECONDS,
        gpu="5",
        allow_shared_gpu=True,
    )
    campaign = Campaign(root, config)
    spec = _spec()
    spec = RunSpec(**{**spec.to_dict(), "gpu": "5"})
    monkeypatch.setattr(orchestrator, "build_specs", lambda *args: [spec])
    monkeypatch.setattr(orchestrator, "_resolve_image_digest", lambda image: "sha256:image")
    monkeypatch.setattr(
        orchestrator,
        "openrouter_account_snapshot",
        lambda key: {
            "effective_remaining_usd": 100.0,
            "key_usage_usd": 1.0,
            "account_total_usage_usd": 2.0,
        },
    )
    foreign_processes = [
        {"pid": 999, "process_name": "other", "used_memory_mib": 1024},
    ]
    monkeypatch.setattr(
        orchestrator,
        "gpu_admission_snapshot",
        lambda selector: {
            "gpu_selector": selector,
            "gpu_uuid": "GPU-busy",
            "compute_processes": foreign_processes,
            "allowed": False,
        },
    )
    dispatched = []

    def fake_run_one(self, item, *, direct_key):
        dispatched.append(item.run_id)
        return RunResult(
            item.run_id,
            "finished",
            0,
            usage={
                "cost_usd": 1.25,
                "budget_exposure_usd": 1.25,
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "cost_final": True,
                "task_result_status": "completed",
            },
        )

    monkeypatch.setattr(Campaign, "_run_one", fake_run_one)
    monkeypatch.setenv("DOCKER_HOST", orchestrator._CORRECTED_DOCKER_HOST)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-unit-test-secret")
    monkeypatch.delenv("OPENROUTER_PROXY_URL", raising=False)
    monkeypatch.delenv("RUN_PROXY_TOKEN", raising=False)

    state = campaign.run(max_new_runs=1)

    assert dispatched == [spec.run_id]
    assert state["results"][spec.run_id]["status"] == "finished"
    run_dir = campaign.paths.run(spec.campaign_id, spec.run_id)
    admission = json.loads((run_dir / "gpu_admission.json").read_text())
    assert admission["allowed"] is False
    assert admission["compute_processes"] == foreign_processes
    assert admission["dispatch_allowed"] is True
    assert admission["owner_override_applied"] is True
    assert admission["admission_policy"] == "owner_authorized_shared_gpu"
    persisted = json.loads(campaign.config_file.read_text())
    assert persisted["allow_shared_gpu"] is True
    manifest = json.loads((campaign.dir / "manifest.json").read_text())
    assert manifest[0]["gpu_admission_policy"] == {
        "allow_shared_gpu": True,
        "mode": "owner_authorized_shared_gpu",
    }


def test_ouroboros_pin_parity_across_build_runtime_and_manifest(tmp_path: Path, monkeypatch):
    root = _root(tmp_path)
    spec = _spec()
    monkeypatch.setattr(orchestrator, "build_specs", lambda *args: [spec])
    campaign = _campaign(root, dry_run=True)
    campaign.run()
    manifest_source = json.loads((campaign.dir / "manifest.json").read_text())[0]["ouroboros_source"]
    assert manifest_source == {
        "version": orchestrator._OUROBOROS_VERSION,
        "sha": orchestrator._OUROBOROS_SHA,
        "tree": orchestrator._OUROBOROS_TREE,
        "describe": orchestrator._OUROBOROS_DESCRIBE,
    }

    project = Path(__file__).parents[1]
    dockerfile = (project / "docker" / "ouroboros.Dockerfile").read_text()
    build_script = (project / "scripts" / "build-images.sh").read_text()
    command = adapter_for("ouroboros").command(spec)[-1]
    assert '--ignore-installed "$(grep \'^pip==\'' in dockerfile
    for value in (
        orchestrator._OUROBOROS_VERSION,
        orchestrator._OUROBOROS_SHA,
        orchestrator._OUROBOROS_TREE,
        orchestrator._OUROBOROS_DESCRIBE,
    ):
        assert value in dockerfile
        assert value in build_script
        assert value in command


def test_max_new_runs_is_invocation_only_and_resume_advances(tmp_path: Path, monkeypatch):
    root = _root(tmp_path)
    first = _spec()
    second = _spec("three-body--ouroboros--gpt-5.6-sol--r2")
    monkeypatch.setattr(orchestrator, "build_specs", lambda *args: [first, second])

    initial = _campaign(root, dry_run=True)
    state = initial.run(max_new_runs=1)
    assert list(state["results"]) == [first.run_id]
    assert state["dispatch_stop"]["reason"] == "max_new_runs"

    resumed = _campaign(root, dry_run=True)
    state = resumed.run(max_new_runs=1)
    assert list(state["results"]) == [first.run_id, second.run_id]
    assert "dispatch_stop" not in state


def test_prepare_only_materializes_manifest_without_key_or_dispatch(
    tmp_path: Path, monkeypatch
):
    root = _root(tmp_path)
    spec = _spec()
    campaign = _campaign(root)
    monkeypatch.setattr(orchestrator, "build_specs", lambda *args: [spec])
    monkeypatch.setattr(orchestrator, "_resolve_image_digest", lambda image: "sha256:image")
    monkeypatch.setattr(
        orchestrator,
        "openrouter_account_snapshot",
        lambda key: (_ for _ in ()).throw(AssertionError("provider metadata was queried")),
    )
    monkeypatch.setattr(
        Campaign,
        "_run_one",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("cell was dispatched")),
    )
    monkeypatch.setattr(
        orchestrator,
        "gpu_admission_snapshot",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("GPU was admitted")),
    )
    monkeypatch.setenv("DOCKER_HOST", orchestrator._CORRECTED_DOCKER_HOST)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_PROXY_URL", raising=False)
    monkeypatch.delenv("RUN_PROXY_TOKEN", raising=False)

    state = campaign.run(prepare_only=True)

    assert state["results"] == {}
    assert state["dispatch_stop"] == {
        "reason": "prepare_only",
        "next_run_id": spec.run_id,
        "at": state["dispatch_stop"]["at"],
    }
    assert campaign.state_file.is_file()
    assert (campaign.dir / "manifest.json").is_file()
    reservation = json.loads(campaign.reservations_file.read_text())
    assert reservation["reserved_usd"] == 0.0
    assert reservation["current_run_id"] == ""
    assert not campaign.paths.run(spec.campaign_id, spec.run_id).exists()


def test_openrouter_headroom_stop_does_not_consume_cell(tmp_path: Path, monkeypatch):
    root = _root(tmp_path)
    spec = _spec()
    campaign = _campaign(root)
    monkeypatch.setattr(orchestrator, "build_specs", lambda *args: [spec])
    monkeypatch.setattr(orchestrator, "_resolve_image_digest", lambda image: "sha256:image")
    monkeypatch.setattr(
        orchestrator,
        "openrouter_account_snapshot",
        lambda key: {
            "effective_remaining_usd": 1.0,
            "key_usage_usd": 10.0,
            "account_total_usage_usd": 20.0,
        },
    )
    monkeypatch.setattr(
        Campaign,
        "_run_one",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("cell was dispatched")),
    )
    monkeypatch.setenv("DOCKER_HOST", orchestrator._CORRECTED_DOCKER_HOST)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-unit-test-secret")
    monkeypatch.delenv("OPENROUTER_PROXY_URL", raising=False)
    monkeypatch.delenv("RUN_PROXY_TOKEN", raising=False)

    state = campaign.run(max_new_runs=1)
    assert state["results"] == {}
    assert state["dispatch_stop"]["next_run_id"] == spec.run_id
    assert state["dispatch_stop"]["reason"] == "openrouter_headroom_below_cell_cap"
    assert not campaign.paths.run(spec.campaign_id, spec.run_id).exists()


def test_paid_campaign_refuses_dirty_benchmark_seed(tmp_path: Path, monkeypatch):
    root = _root(tmp_path)
    spec = _spec()
    campaign = _campaign(root)
    monkeypatch.setattr(orchestrator, "build_specs", lambda *args: [spec])
    monkeypatch.setenv("DOCKER_HOST", orchestrator._CORRECTED_DOCKER_HOST)
    (root / "tasks" / "three-body" / "prompt.md").write_text("changed", encoding="utf-8")

    with pytest.raises(RuntimeError, match="dirty benchmark seed"):
        campaign.run(max_new_runs=1)


def test_manifest_is_write_once_and_resume_refuses_prompt_drift(tmp_path: Path, monkeypatch):
    root = _root(tmp_path)
    spec = _spec()
    monkeypatch.setattr(orchestrator, "build_specs", lambda *args: [spec])
    campaign = _campaign(root, dry_run=True)
    campaign.run(max_new_runs=1)
    manifest_before = (campaign.dir / "manifest.json").read_bytes()
    (root / "tasks" / "three-body" / "prompt.md").write_text("changed", encoding="utf-8")

    with pytest.raises(RuntimeError, match="manifest drift"):
        _campaign(root, dry_run=True).run(max_new_runs=1)
    assert (campaign.dir / "manifest.json").read_bytes() == manifest_before


def test_startup_scrubs_malformed_stale_key_then_refuses(tmp_path: Path, monkeypatch):
    root = _root(tmp_path)
    spec = _spec()
    campaign = _campaign(root, dry_run=True)
    monkeypatch.setattr(orchestrator, "build_specs", lambda *args: [spec])
    settings = adapter_for("ouroboros").settings_path(  # type: ignore[attr-defined]
        campaign.paths.run(spec.campaign_id, spec.run_id)
    )
    settings.parent.mkdir(parents=True)
    settings.write_text('{"OPENROUTER_API_KEY":"stale-secret"', encoding="utf-8")

    with pytest.raises(RuntimeError, match="were scrubbed"):
        campaign.run(max_new_runs=1)
    assert json.loads(settings.read_text()) == {"OPENROUTER_API_KEY": ""}
    assert "stale-secret" not in settings.read_text()


def test_evaluator_failed_status_stops_campaign_after_accounting(tmp_path: Path, monkeypatch):
    root = _root(tmp_path)
    spec = _spec()
    campaign = _campaign(root)
    monkeypatch.setattr(orchestrator, "build_specs", lambda *args: [spec])
    monkeypatch.setattr(orchestrator, "_resolve_image_digest", lambda image: "sha256:image")
    monkeypatch.setattr(
        orchestrator,
        "openrouter_account_snapshot",
        lambda key: {
            "effective_remaining_usd": 100.0,
            "key_usage_usd": 1.0,
            "account_total_usage_usd": 2.0,
        },
    )
    monkeypatch.setattr(
        orchestrator,
        "gpu_admission_snapshot",
        lambda selector: {"gpu_uuid": "GPU-free", "compute_processes": [], "allowed": True},
    )
    monkeypatch.setattr(
        Campaign,
        "_run_one",
        lambda self, item, *, direct_key: RunResult(
            item.run_id,
            "failed",
            0,
            usage={
                "cost_usd": 0.5,
                "budget_exposure_usd": 0.5,
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "cost_final": True,
                "task_result_status": "completed",
            },
            error="evaluator precondition failed",
        ),
    )
    monkeypatch.setenv("DOCKER_HOST", orchestrator._CORRECTED_DOCKER_HOST)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-unit-test-secret")
    monkeypatch.delenv("OPENROUTER_PROXY_URL", raising=False)
    monkeypatch.delenv("RUN_PROXY_TOKEN", raising=False)

    with pytest.raises(RuntimeError, match="evaluator failed"):
        campaign.run(max_new_runs=1)
    saved = json.loads(campaign.state_file.read_text())
    assert saved["results"][spec.run_id]["status"] == "failed"
    assert saved["results"][spec.run_id]["usage"]["budget_exposure_usd"] == 0.5


def test_post_run_account_failure_preserves_typed_task_result_and_charges_cap(
    tmp_path: Path, monkeypatch
):
    root = _root(tmp_path)
    spec = _spec()
    campaign = _campaign(root)
    monkeypatch.setattr(orchestrator, "build_specs", lambda *args: [spec])
    monkeypatch.setattr(orchestrator, "_resolve_image_digest", lambda image: "sha256:image")
    snapshots = 0

    def account_snapshot(key):
        nonlocal snapshots
        snapshots += 1
        if snapshots == 2:
            raise RuntimeError("synthetic reconciliation outage")
        return {
            "effective_remaining_usd": 100.0,
            "key_usage_usd": 1.0,
            "account_total_usage_usd": 2.0,
        }

    monkeypatch.setattr(orchestrator, "openrouter_account_snapshot", account_snapshot)
    monkeypatch.setattr(
        orchestrator,
        "gpu_admission_snapshot",
        lambda selector: {"gpu_uuid": "GPU-free", "compute_processes": [], "allowed": True},
    )
    monkeypatch.setattr(
        Campaign,
        "_run_one",
        lambda self, item, *, direct_key: RunResult(
            item.run_id,
            "finished",
            0,
            usage={
                "cost_usd": 6.25,
                "budget_exposure_usd": 0.5,
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "cost_final": True,
                "task_result_status": "completed",
                "task_reason_code": "completed",
                "task_review_status": "advisory_pass",
            },
        ),
    )
    monkeypatch.setenv("DOCKER_HOST", orchestrator._CORRECTED_DOCKER_HOST)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-unit-test-secret")
    monkeypatch.delenv("OPENROUTER_PROXY_URL", raising=False)
    monkeypatch.delenv("RUN_PROXY_TOKEN", raising=False)

    with pytest.raises(RuntimeError, match="synthetic reconciliation outage"):
        campaign.run(max_new_runs=1)
    saved = json.loads(campaign.state_file.read_text())
    usage = saved["results"][spec.run_id]["usage"]
    assert usage["task_result_status"] == "completed"
    assert usage["task_review_status"] == "advisory_pass"
    assert usage["budget_exposure_usd"] == spec.budget_usd
    assert usage["cost_accounting_status"] == "post_run_reconciliation_exception"
    reservation = json.loads(campaign.reservations_file.read_text())
    assert reservation["settled_exposure_usd"] == spec.budget_usd
    assert reservation["unresolved_usd"] == 0.0


@pytest.mark.parametrize(
    ("verb", "extra"),
    [
        ("run", ["--campaign-id", "corrected", "--harness", "ouroboros"]),
        ("resume", ["corrected"]),
    ],
)
def test_cli_forwards_invocation_only_max_new_runs_remotely(
    tmp_path: Path, monkeypatch, verb: str, extra: list[str]
):
    observed = {}

    def fake_remote(root, host, args):
        observed.update({"root": root, "host": host, "args": args})
        return 17

    monkeypatch.setattr(cli, "sync_and_run_remote", fake_remote)
    argv = ["--root", str(tmp_path), verb, *extra, "--host", "bench-host", "--max-new-runs", "1"]
    assert cli.main(argv) == 17
    assert observed["host"] == "bench-host"
    assert "--max-new-runs" in observed["args"]
    assert observed["args"][observed["args"].index("--max-new-runs") + 1] == "1"
    assert "max_new_runs" not in CampaignConfig.__dataclass_fields__


def test_cli_forwards_prepare_only_remotely(tmp_path: Path, monkeypatch):
    observed = {}

    def fake_remote(root, host, args):
        observed.update({"root": root, "host": host, "args": args})
        return 17

    monkeypatch.setattr(cli, "sync_and_run_remote", fake_remote)
    argv = [
        "--root", str(tmp_path), "run", "--campaign-id", "corrected",
        "--harness", "ouroboros", "--host", "bench-host", "--prepare-only",
    ]
    assert cli.main(argv) == 17
    assert observed["host"] == "bench-host"
    assert "--prepare-only" in observed["args"]


def test_cli_forwards_shared_gpu_opt_in_remotely(tmp_path: Path, monkeypatch):
    observed = {}

    def fake_remote(root, host, args):
        observed.update({"root": root, "host": host, "args": args})
        return 17

    monkeypatch.setattr(cli, "sync_and_run_remote", fake_remote)
    argv = [
        "--root", str(tmp_path), "run", "--campaign-id", "corrected",
        "--harness", "ouroboros", "--host", "bench-host", "--allow-shared-gpu",
    ]
    assert cli.main(argv) == 17
    assert "--allow-shared-gpu" in observed["args"]


def test_cli_resume_restores_persisted_shared_gpu_policy(tmp_path: Path, monkeypatch):
    campaign_dir = tmp_path / ".harnessblog" / "campaigns" / "corrected"
    campaign_dir.mkdir(parents=True)
    (campaign_dir / "state.json").write_text("{}", encoding="utf-8")
    (campaign_dir / "campaign_config.json").write_text(
        json.dumps({"campaign_id": "corrected", "allow_shared_gpu": True}),
        encoding="utf-8",
    )
    observed = {}

    class RecordingCampaign:
        def __init__(self, root, config, dry_run=False):
            observed.update({"root": root, "config": config, "dry_run": dry_run})

        def run(self, **kwargs):
            observed["run_kwargs"] = kwargs
            return {"campaign_id": "corrected"}

    monkeypatch.setattr(cli, "Campaign", RecordingCampaign)

    assert cli.main(["--root", str(tmp_path), "resume", "corrected", "--dry-run"]) == 0
    assert observed["config"].allow_shared_gpu is True
    assert observed["dry_run"] is True


def test_cli_rejects_dry_run_prepare_only(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        cli,
        "sync_and_run_remote",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("remote run started")),
    )
    argv = [
        "--root", str(tmp_path), "run", "--campaign-id", "corrected",
        "--harness", "ouroboros", "--host", "bench-host", "--dry-run",
        "--prepare-only",
    ]
    assert cli.main(argv) == 2

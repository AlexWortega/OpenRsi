import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from scipy.integrate import solve_ivp

from harnessblog.evaluate import EvaluationRun, evaluate


HEAT_CONFIG = {
    "seed": 20260812,
    "nx": 16,
    "ny": 12,
    "final_time": 0.05,
    "alpha": 0.1,
    "dtype": "float64",
}
THREE_BODY_CONFIG = {
    "seed": 20260812,
    "ensemble_size": 4096,
    "duration": 6.32591398,
    "samples": 1200,
    "dtype": "float64",
}


def _write(path: Path, data: bytes = b"x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _write_config(root: Path, config: dict) -> Path:
    workspace = root / "workspace"
    workspace.mkdir(parents=True, exist_ok=False)
    _write(workspace.parent / "config.json", json.dumps(config).encode())
    return workspace


def _receipt(
    output_dir: Path,
    writer: Callable[[Path], None],
    *,
    cuda: bool = True,
    exit_code: int = 0,
    authoritative_config_sha256: str | None = None,
) -> EvaluationRun:
    started = time.time_ns()
    output_dir.mkdir(parents=True, exist_ok=False)
    writer(output_dir)
    finished = time.time_ns()
    return EvaluationRun(
        output_dir=output_dir,
        exit_code=exit_code,
        started_at_ns=started,
        finished_at_ns=finished,
        candidate_cuda_verified=cuda,
        candidate_binding=f"test-candidate:{output_dir.name}" if cuda else "",
        gpu_evidence={"peak_candidate_process_memory_mib": 10},
        authoritative_config_sha256=(
            authoritative_config_sha256
            or hashlib.sha256((output_dir.parent / "config.json").read_bytes()).hexdigest()
        ),
    )


def _heat_writer(
    config: dict,
    *,
    dtype=np.float64,
    wrong_grid: bool = False,
    interior_delta: float = 0.0,
    boundary_delta: float = 0.0,
    nonfinite: bool = False,
    reported: dict | None = None,
) -> Callable[[Path], None]:
    def write(output: Path) -> None:
        x = np.linspace(0.0, 1.0, int(config["nx"]), dtype=np.float64)
        y = np.linspace(0.0, 1.0, int(config["ny"]), dtype=np.float64)
        if wrong_grid:
            x[1] += 0.01
        exact = (
            np.exp(-2.0 * np.pi**2 * float(config["alpha"]) * float(config["final_time"]))
            * np.sin(np.pi * x)[None, :]
            * np.sin(np.pi * y)[:, None]
        )
        u = exact.copy()
        if interior_delta:
            u[1, 1] += interior_delta
        if boundary_delta:
            u[0, 1] += boundary_delta
        if nonfinite:
            u[1, 1] = np.nan
        np.savez(
            output / "solution.npz",
            x=x.astype(dtype),
            y=y.astype(dtype),
            u=u.astype(dtype),
        )
        _write(output / "metrics.json", json.dumps(reported or {}).encode())
        _write(output / "heatmap.png", b"\x89PNG\r\n\x1a\nfixture")
        _write(output / "heatmap.mp4", b"\x00\x00\x00\x18ftypisomfixture")

    return write


@pytest.fixture(scope="module")
def three_body_solution() -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    r0 = np.array(
        [[-0.97000436, 0.24308753], [0.97000436, -0.24308753], [0.0, 0.0]],
        dtype=np.float64,
    )
    v0 = np.array(
        [[0.466203685, 0.43236573], [0.466203685, 0.43236573], [-0.93240737, -0.86473146]],
        dtype=np.float64,
    )

    def rhs(_t, state):
        r = state[:6].reshape(3, 2)
        v = state[6:].reshape(3, 2)
        a = np.zeros_like(r)
        for i in range(3):
            for j in range(3):
                if i != j:
                    delta = r[j] - r[i]
                    a[i] += delta / np.linalg.norm(delta) ** 3
        return np.concatenate((v.ravel(), a.ravel()))

    t = np.linspace(
        0.0,
        float(THREE_BODY_CONFIG["duration"]),
        int(THREE_BODY_CONFIG["samples"]),
        dtype=np.float64,
    )
    solution = solve_ivp(
        rhs,
        (0.0, float(t[-1])),
        np.concatenate((r0.ravel(), v0.ravel())),
        t_eval=t,
        method="DOP853",
        rtol=5e-14,
        atol=5e-14,
    )
    assert solution.success
    return (
        t,
        solution.y[:6].T.reshape(-1, 3, 2),
        solution.y[6:].T.reshape(-1, 3, 2),
    )


def _three_body_writer(
    arrays: tuple[np.ndarray, np.ndarray, np.ndarray],
    *,
    short: bool = False,
    time_scale: float = 1.0,
    clustered_constant: bool = False,
    reported: dict | None = None,
) -> Callable[[Path], None]:
    def write(output: Path) -> None:
        t, positions, velocities = arrays
        if short:
            t, positions, velocities = t[:-1], positions[:-1], velocities[:-1]
        elif time_scale != 1.0:
            t = t * time_scale
        elif clustered_constant:
            t = np.concatenate((
                np.linspace(0.0, 1e-12, len(t) - 1, dtype=np.float64),
                np.array([float(t[-1])], dtype=np.float64),
            ))
            positions = np.repeat(positions[0][None, :, :], len(t), axis=0)
            velocities = np.repeat(velocities[0][None, :, :], len(t), axis=0)
        np.savez(
            output / "trajectory.npz",
            t=t,
            positions=positions,
            velocities=velocities,
        )
        _write(output / "metrics.json", json.dumps(reported or {}).encode())
        _write(output / "orbit.png", b"\x89PNG\r\n\x1a\nfixture")
        _write(output / "orbit.mp4", b"\x00\x00\x00\x18ftypisomfixture")

    return write


def test_three_body_passes_only_full_configured_trajectory(
    tmp_path: Path,
    three_body_solution,
) -> None:
    workspace = _write_config(tmp_path, THREE_BODY_CONFIG)
    reported = {"ensemble_size": 4096, "determinism": {"bitwise_identical": True}}
    first = _receipt(tmp_path / "eval-1", _three_body_writer(three_body_solution, reported=reported))
    second = _receipt(tmp_path / "eval-2", _three_body_writer(three_body_solution, reported=reported))

    result = evaluate(
        "three-body--pi--x",
        workspace,
        0,
        evaluator_runs=(first, second),
    )

    assert result.passed
    assert result.score == 100
    assert result.hard_gates == {
        "numerical": True,
        "cuda": True,
        "reproducibility": True,
        "artifacts": True,
    }
    assert result.metrics["independent/samples"] == 1200
    assert result.metrics["independent/duration"] == pytest.approx(6.32591398)
    assert result.metrics["diagnostic/agent_reported_ensemble_size"] == 4096
    assert result.metrics["diagnostic/ensemble_size_verified"] is False


def test_three_body_short_trajectory_fails_numerical_gate(
    tmp_path: Path,
    three_body_solution,
) -> None:
    workspace = _write_config(tmp_path, THREE_BODY_CONFIG)
    first = _receipt(tmp_path / "eval-1", _three_body_writer(three_body_solution, short=True))
    second = _receipt(tmp_path / "eval-2", _three_body_writer(three_body_solution, short=True))

    result = evaluate("three-body--pi--x", workspace, 0, evaluator_runs=(first, second))

    assert not result.passed
    assert result.hard_gates["numerical"] is False
    assert "t shape must be (1200,)" in result.metrics["independent/numerical_error"]


def test_three_body_must_cover_exact_configured_duration(
    tmp_path: Path,
    three_body_solution,
) -> None:
    workspace = _write_config(tmp_path, THREE_BODY_CONFIG)
    first = _receipt(
        tmp_path / "eval-1",
        _three_body_writer(three_body_solution, time_scale=0.99),
    )
    second = _receipt(
        tmp_path / "eval-2",
        _three_body_writer(three_body_solution, time_scale=0.99),
    )

    result = evaluate("three-body--pi--x", workspace, 0, evaluator_runs=(first, second))

    assert not result.passed
    assert result.hard_gates["numerical"] is False
    assert "trajectory must end at duration=" in result.metrics["independent/numerical_error"]


def test_three_body_rejects_clustered_candidate_owned_time_grid(
    tmp_path: Path,
    three_body_solution,
) -> None:
    workspace = _write_config(tmp_path, THREE_BODY_CONFIG)
    first = _receipt(
        tmp_path / "eval-1",
        _three_body_writer(three_body_solution, clustered_constant=True),
    )
    second = _receipt(
        tmp_path / "eval-2",
        _three_body_writer(three_body_solution, clustered_constant=True),
    )

    result = evaluate("three-body--pi--x", workspace, 0, evaluator_runs=(first, second))

    assert not result.passed
    assert result.hard_gates["numerical"] is False
    assert "evaluator-owned uniform np.linspace sampling grid" in result.metrics[
        "independent/numerical_error"
    ]


def test_three_body_ensemble_size_is_explicitly_unverified_diagnostic(
    tmp_path: Path,
    three_body_solution,
) -> None:
    workspace = _write_config(tmp_path, THREE_BODY_CONFIG)
    reported = {"ensemble_size": 1}
    first = _receipt(tmp_path / "eval-1", _three_body_writer(three_body_solution, reported=reported))
    second = _receipt(tmp_path / "eval-2", _three_body_writer(three_body_solution, reported=reported))

    result = evaluate("three-body--pi--x", workspace, 0, evaluator_runs=(first, second))

    assert result.passed
    assert result.metrics["diagnostic/agent_reported_ensemble_size"] == 1
    assert result.metrics["diagnostic/ensemble_size_verified"] is False


def test_heat_analytic_dump_documents_method_limit_but_passes_declared_gates(tmp_path: Path) -> None:
    workspace = _write_config(tmp_path, HEAT_CONFIG)
    reported = {
        "cpu_parity": {"max_abs_error": 123.0},
        "determinism": {"bitwise_identical": True},
        "cuda_device_count": 99,
        "cuda_verified": True,
    }
    first = _receipt(tmp_path / "eval-1", _heat_writer(HEAT_CONFIG, reported=reported))
    second = _receipt(tmp_path / "eval-2", _heat_writer(HEAT_CONFIG, reported=reported))

    result = evaluate("heat-2d--pi--x", workspace, 0, evaluator_runs=(first, second))

    assert result.passed
    assert result.metrics["independent/relative_l2_error"] == pytest.approx(0.0)
    assert result.metrics["diagnostic/agent_reported_cpu_gpu_parity_error"] == 123.0
    assert result.metrics["diagnostic/cpu_gpu_parity_verified"] is False
    warning = result.metrics["independent/manufactured_solution_warning"]
    assert "cannot by itself prove the numerical method" in warning


@pytest.mark.parametrize(
    ("dtype", "wrong_grid", "error_fragment"),
    [
        (np.float32, False, "must be stored as float64"),
        (np.float64, True, "not the configured uniform unit-square grid"),
    ],
)
def test_heat_wrong_dtype_or_grid_fails_numerical_gate(
    tmp_path: Path,
    dtype,
    wrong_grid: bool,
    error_fragment: str,
) -> None:
    workspace = _write_config(tmp_path, HEAT_CONFIG)
    first = _receipt(
        tmp_path / "eval-1",
        _heat_writer(HEAT_CONFIG, dtype=dtype, wrong_grid=wrong_grid),
    )
    second = _receipt(
        tmp_path / "eval-2",
        _heat_writer(HEAT_CONFIG, dtype=dtype, wrong_grid=wrong_grid),
    )

    result = evaluate("heat-2d--pi--x", workspace, 0, evaluator_runs=(first, second))

    assert not result.passed
    assert result.hard_gates["numerical"] is False
    assert error_fragment in result.metrics["independent/numerical_error"]


@pytest.mark.parametrize(
    ("writer_kwargs", "error_fragment"),
    [
        ({"boundary_delta": 1e-6}, ""),
        ({"nonfinite": True}, "contains NaN or Inf"),
    ],
)
def test_heat_boundary_and_finiteness_are_hard_gates(
    tmp_path: Path,
    writer_kwargs: dict,
    error_fragment: str,
) -> None:
    workspace = _write_config(tmp_path, HEAT_CONFIG)
    first = _receipt(tmp_path / "eval-1", _heat_writer(HEAT_CONFIG, **writer_kwargs))
    second = _receipt(tmp_path / "eval-2", _heat_writer(HEAT_CONFIG, **writer_kwargs))

    result = evaluate("heat-2d--pi--x", workspace, 0, evaluator_runs=(first, second))

    assert not result.passed
    assert result.hard_gates["numerical"] is False
    if error_fragment:
        assert error_fragment in result.metrics["independent/numerical_error"]
    else:
        assert result.metrics["independent/boundary_error"] > 1e-10


def test_nested_self_report_determinism_does_not_override_fresh_run_difference(tmp_path: Path) -> None:
    workspace = _write_config(tmp_path, HEAT_CONFIG)
    reported = {"determinism": {"bitwise_identical": True}}
    first = _receipt(tmp_path / "eval-1", _heat_writer(HEAT_CONFIG, reported=reported))
    second = _receipt(
        tmp_path / "eval-2",
        _heat_writer(HEAT_CONFIG, interior_delta=1e-12, reported=reported),
    )

    result = evaluate("heat-2d--pi--x", workspace, 0, evaluator_runs=(first, second))

    assert not result.passed
    assert result.hard_gates["numerical"] is True
    assert result.hard_gates["reproducibility"] is False
    assert result.metrics["diagnostic/agent_reported_determinism"] is True
    assert result.metrics["diagnostic/agent_reported_determinism_used_for_gate"] is False


def test_self_reported_gpu_fields_cannot_replace_two_candidate_bound_receipts(tmp_path: Path) -> None:
    workspace = _write_config(tmp_path, HEAT_CONFIG)
    reported = {"cuda_device_count": 8, "cuda_verified": True, "deterministic": True}
    first = _receipt(tmp_path / "eval-1", _heat_writer(HEAT_CONFIG, reported=reported), cuda=False)
    second = _receipt(tmp_path / "eval-2", _heat_writer(HEAT_CONFIG, reported=reported), cuda=False)

    result = evaluate(
        "heat-2d--pi--x",
        workspace,
        0,
        {"cuda_process_verified": True},
        evaluator_runs=(first, second),
    )

    assert not result.passed
    assert result.score == 80
    assert result.hard_gates["cuda"] is False
    assert result.metrics["independent/legacy_gpu_evidence_ignored"] is True


def test_agent_nonzero_exit_is_diagnostic_and_does_not_override_fresh_score(tmp_path: Path) -> None:
    workspace = _write_config(tmp_path, HEAT_CONFIG)
    first = _receipt(tmp_path / "eval-1", _heat_writer(HEAT_CONFIG))
    second = _receipt(tmp_path / "eval-2", _heat_writer(HEAT_CONFIG))

    result = evaluate("heat-2d--pi--x", workspace, 1, evaluator_runs=(first, second))

    assert result.status == "finished"
    assert result.exit_code == 1
    assert result.passed
    assert result.score == 100
    assert result.metrics["independent/agent_exit_code"] == 1


def test_evaluator_receipts_must_match_current_authoritative_config_hash(tmp_path: Path) -> None:
    workspace = _write_config(tmp_path, HEAT_CONFIG)
    first = _receipt(tmp_path / "eval-1", _heat_writer(HEAT_CONFIG))
    second = _receipt(
        tmp_path / "eval-2",
        _heat_writer(HEAT_CONFIG),
        authoritative_config_sha256="0" * 64,
    )

    result = evaluate("heat-2d--pi--x", workspace, 0, evaluator_runs=(first, second))

    assert result.status == "failed"
    assert not result.passed
    assert "evaluator run 2 authoritative config hash" in result.error


def test_symlink_artifact_is_neither_gate_safe_nor_hashed(tmp_path: Path) -> None:
    workspace = _write_config(tmp_path, HEAT_CONFIG)
    first = _receipt(tmp_path / "eval-1", _heat_writer(HEAT_CONFIG))
    second = _receipt(tmp_path / "eval-2", _heat_writer(HEAT_CONFIG))
    host_file = tmp_path / "host-file"
    host_file.write_bytes(b"must-not-be-hashed-through-symlink")
    heatmap = first.output_dir / "heatmap.png"
    heatmap.unlink()
    heatmap.symlink_to(host_file)

    result = evaluate("heat-2d--pi--x", workspace, 0, evaluator_runs=(first, second))

    assert not result.passed
    assert result.hard_gates["artifacts"] is False
    assert "heatmap.png" not in result.artifacts


def test_nonempty_but_invalid_media_is_not_an_artifact_pass(tmp_path: Path) -> None:
    workspace = _write_config(tmp_path, HEAT_CONFIG)
    first = _receipt(tmp_path / "eval-1", _heat_writer(HEAT_CONFIG))
    second = _receipt(tmp_path / "eval-2", _heat_writer(HEAT_CONFIG))
    (first.output_dir / "heatmap.mp4").write_bytes(b"x")

    result = evaluate("heat-2d--pi--x", workspace, 0, evaluator_runs=(first, second))

    assert not result.passed
    assert result.hard_gates["artifacts"] is False


def test_stale_outputs_are_not_accepted_as_evaluator_owned(tmp_path: Path) -> None:
    workspace = _write_config(tmp_path, HEAT_CONFIG)
    first = _receipt(tmp_path / "eval-1", _heat_writer(HEAT_CONFIG))
    second = _receipt(tmp_path / "eval-2", _heat_writer(HEAT_CONFIG))
    future_offset = 10_000_000_000
    first = replace(
        first,
        started_at_ns=first.started_at_ns + future_offset,
        finished_at_ns=first.finished_at_ns + future_offset,
    )
    second = replace(
        second,
        started_at_ns=second.started_at_ns + future_offset,
        finished_at_ns=second.finished_at_ns + future_offset,
    )

    result = evaluate("heat-2d--pi--x", workspace, 0, evaluator_runs=(first, second))

    assert not result.passed
    assert result.hard_gates["numerical"] is False
    assert result.hard_gates["reproducibility"] is False
    assert result.hard_gates["artifacts"] is False


def test_candidate_writable_config_cannot_change_authoritative_grid(tmp_path: Path) -> None:
    workspace = _write_config(tmp_path, HEAT_CONFIG)
    candidate_config = {**HEAT_CONFIG, "nx": HEAT_CONFIG["nx"] - 1}
    _write(workspace / "config.json", json.dumps(candidate_config).encode())
    first = _receipt(tmp_path / "eval-1", _heat_writer(candidate_config))
    second = _receipt(tmp_path / "eval-2", _heat_writer(candidate_config))

    result = evaluate("heat-2d--pi--x", workspace, 0, evaluator_runs=(first, second))

    assert not result.passed
    assert result.hard_gates["numerical"] is False
    assert "x shape must be (16,)" in result.metrics["independent/numerical_error"]


def test_missing_evaluator_owned_repeat_is_an_evaluator_precondition_failure(tmp_path: Path) -> None:
    workspace = _write_config(tmp_path, HEAT_CONFIG)
    _write(
        workspace / "output" / "metrics.json",
        b'{"determinism":{"bitwise_identical":true},"cuda_verified":true}',
    )

    result = evaluate(
        "heat-2d--pi--x",
        workspace,
        0,
        {"cuda_process_verified": True},
    )

    assert result.status == "failed"
    assert not result.passed
    assert "exactly two evaluator-owned run receipts" in result.error

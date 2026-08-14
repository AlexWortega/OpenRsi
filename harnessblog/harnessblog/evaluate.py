from __future__ import annotations

import hashlib
import json
import math
import os
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from scipy.integrate import solve_ivp

from .io import sha256_file
from .models import RunResult


WEIGHTS = {"numerical": 50.0, "cuda": 20.0, "reproducibility": 15.0, "artifacts": 15.0}

_TASK_DATA_FILE = {"three-body": "trajectory.npz", "heat-2d": "solution.npz"}
_TASK_ARRAY_KEYS = {
    "three-body": ("t", "positions", "velocities"),
    "heat-2d": ("x", "y", "u"),
}
_TASK_ARTIFACTS = {
    "three-body": ("metrics.json", "trajectory.npz", "orbit.png", "orbit.mp4"),
    "heat-2d": ("metrics.json", "solution.npz", "heatmap.png", "heatmap.mp4"),
}

# Some filesystems expose only second-resolution mtimes. The receipt still catches outputs
# from an earlier solve while avoiding a false failure at a timestamp boundary.
_FRESHNESS_SLOP_NS = 2_000_000_000


@dataclass(frozen=True)
class EvaluationRun:
    """Receipt for one evaluator-owned ``run.sh`` execution.

    ``started_at_ns`` and ``finished_at_ns`` must come from ``time.time_ns()`` around the
    subprocess. ``output_dir`` must be a newly-created, run-specific directory. CUDA evidence
    is deliberately a runner-authored fact: the evaluator requires an external binding between
    the observed CUDA process and this exact candidate execution, never an agent-written metric
    or an unrelated process that happened to appear on the shared GPU.
    """

    output_dir: Path
    exit_code: int
    started_at_ns: int
    finished_at_ns: int
    candidate_cuda_verified: bool
    candidate_binding: str
    gpu_evidence: Mapping[str, Any] | None = None
    authoritative_config_sha256: str = ""


def _task_from_run_id(run_id: str) -> str:
    if run_id.startswith("three-body"):
        return "three-body"
    if run_id.startswith("heat-2d"):
        return "heat-2d"
    raise ValueError(f"unknown task in run id: {run_id}")


def _read_config(path: Path) -> dict[str, Any]:
    loaded = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError("config.json must contain an object")
    return loaded


def _config_int(config: Mapping[str, Any], key: str, *, minimum: int = 1) -> int:
    value = config.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"config {key} must be an integer >= {minimum}")
    return value


def _config_float(config: Mapping[str, Any], key: str, *, positive: bool = False) -> float:
    value = config.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"config {key} must be numeric")
    result = float(value)
    if not math.isfinite(result) or (positive and result <= 0):
        raise ValueError(f"config {key} must be finite{' and positive' if positive else ''}")
    return result


def _require_float64(name: str, array: np.ndarray) -> None:
    if array.dtype != np.dtype(np.float64):
        raise ValueError(f"{name} must be stored as float64, got {array.dtype}")


def _load_npz(path: Path, keys: Sequence[str]) -> dict[str, np.ndarray]:
    with np.load(path, allow_pickle=False) as data:
        missing = [key for key in keys if key not in data.files]
        if missing:
            raise ValueError(f"missing arrays in {path.name}: {', '.join(missing)}")
        return {key: np.asarray(data[key]) for key in keys}


def _three_body_arrays(path: Path, config: Mapping[str, Any]) -> dict[str, np.ndarray]:
    if config.get("dtype") != "float64":
        raise ValueError("three-body config dtype must be float64")
    samples = _config_int(config, "samples", minimum=2)
    duration = _config_float(config, "duration", positive=True)
    arrays = _load_npz(path, _TASK_ARRAY_KEYS["three-body"])
    t = arrays["t"]
    positions = arrays["positions"]
    velocities = arrays["velocities"]
    for name, array in arrays.items():
        _require_float64(name, array)
    if t.shape != (samples,):
        raise ValueError(f"t shape must be ({samples},), got {t.shape}")
    if positions.shape != (samples, 3, 2):
        raise ValueError(f"positions shape must be ({samples}, 3, 2), got {positions.shape}")
    if velocities.shape != positions.shape:
        raise ValueError(f"velocities shape must equal positions shape, got {velocities.shape}")
    if not all(np.isfinite(array).all() for array in arrays.values()):
        raise ValueError("three-body output contains NaN or Inf")
    if not np.all(np.diff(t) > 0):
        raise ValueError("t must be strictly increasing")
    endpoint_atol = max(1e-12, abs(duration) * 1e-12)
    if not math.isclose(float(t[0]), 0.0, rel_tol=0.0, abs_tol=endpoint_atol):
        raise ValueError(f"trajectory must start at t=0, got {t[0]}")
    if not math.isclose(float(t[-1]), duration, rel_tol=0.0, abs_tol=endpoint_atol):
        raise ValueError(f"trajectory must end at duration={duration}, got {t[-1]}")
    expected_t = np.linspace(0.0, duration, samples, dtype=np.float64)
    if not np.array_equal(t, expected_t):
        raise ValueError("t must equal the evaluator-owned uniform np.linspace sampling grid")
    return arrays


def _three_body_metrics(path: Path, config: Mapping[str, Any]) -> dict[str, float | bool | int]:
    arrays = _three_body_arrays(path, config)
    t = arrays["t"]
    positions = arrays["positions"]
    velocities = arrays["velocities"]
    r0 = np.array(
        [[-0.97000436, 0.24308753], [0.97000436, -0.24308753], [0.0, 0.0]],
        dtype=np.float64,
    )
    v0 = np.array(
        [[0.466203685, 0.43236573], [0.466203685, 0.43236573], [-0.93240737, -0.86473146]],
        dtype=np.float64,
    )

    def rhs(_t: float, state: np.ndarray) -> np.ndarray:
        r = state[:6].reshape(3, 2)
        v = state[6:].reshape(3, 2)
        a = np.zeros_like(r)
        for i in range(3):
            for j in range(3):
                if i != j:
                    delta = r[j] - r[i]
                    distance = np.linalg.norm(delta)
                    if distance == 0:
                        raise ValueError("three-body collision in reference integration")
                    a[i] += delta / distance**3
        return np.concatenate((v.ravel(), a.ravel()))

    reference = solve_ivp(
        rhs,
        (0.0, float(t[-1])),
        np.concatenate((r0.ravel(), v0.ravel())),
        method="DOP853",
        t_eval=t,
        rtol=5e-14,
        atol=5e-14,
    )
    if not reference.success or reference.y.shape != (12, len(t)):
        raise ValueError(f"reference integration failed: {reference.message}")
    ref_r = reference.y[:6].T.reshape(-1, 3, 2)
    ref_v = reference.y[6:].T.reshape(-1, 3, 2)
    state_delta = np.concatenate(((positions - ref_r).ravel(), (velocities - ref_v).ravel()))
    rms = float(np.sqrt(np.mean(np.square(state_delta))))
    kinetic = 0.5 * np.sum(velocities * velocities, axis=(1, 2))
    potential = np.zeros(len(t), dtype=np.float64)
    for i, j in ((0, 1), (0, 2), (1, 2)):
        separation = np.linalg.norm(positions[:, i] - positions[:, j], axis=1)
        if np.any(separation == 0):
            raise ValueError("three-body output contains a collision singularity")
        potential -= 1.0 / separation
    energy = kinetic + potential
    if not math.isfinite(float(energy[0])) or float(energy[0]) == 0:
        raise ValueError("invalid initial total energy")
    energy_drift = float(np.max(np.abs((energy - energy[0]) / energy[0])))
    initial_momentum = np.sum(velocities[0], axis=0)
    momentum_drift = float(
        np.max(np.linalg.norm(np.sum(velocities, axis=1) - initial_momentum, axis=1))
    )
    return {
        "schema_valid": True,
        "stored_float64": True,
        "finite": True,
        "samples": len(t),
        "duration": float(t[-1]),
        "rms_state_error": rms,
        "energy_drift": energy_drift,
        "momentum_drift": momentum_drift,
    }


def _heat_arrays(path: Path, config: Mapping[str, Any]) -> dict[str, np.ndarray]:
    if config.get("dtype") != "float64":
        raise ValueError("heat config dtype must be float64")
    nx = _config_int(config, "nx", minimum=2)
    ny = _config_int(config, "ny", minimum=2)
    arrays = _load_npz(path, _TASK_ARRAY_KEYS["heat-2d"])
    x = arrays["x"]
    y = arrays["y"]
    u = arrays["u"]
    for name, array in arrays.items():
        _require_float64(name, array)
    if x.shape != (nx,):
        raise ValueError(f"x shape must be ({nx},), got {x.shape}")
    if y.shape != (ny,):
        raise ValueError(f"y shape must be ({ny},), got {y.shape}")
    if u.shape != (ny, nx):
        raise ValueError(f"u shape must be ({ny}, {nx}), got {u.shape}")
    if not all(np.isfinite(array).all() for array in arrays.values()):
        raise ValueError("heat output contains NaN or Inf")
    expected_x = np.linspace(0.0, 1.0, nx, dtype=np.float64)
    expected_y = np.linspace(0.0, 1.0, ny, dtype=np.float64)
    if not np.allclose(x, expected_x, rtol=0.0, atol=1e-12):
        raise ValueError("x is not the configured uniform unit-square grid")
    if not np.allclose(y, expected_y, rtol=0.0, atol=1e-12):
        raise ValueError("y is not the configured uniform unit-square grid")
    return arrays


def _heat_metrics(path: Path, config: Mapping[str, Any]) -> dict[str, float | bool | int]:
    arrays = _heat_arrays(path, config)
    x = arrays["x"]
    y = arrays["y"]
    u = arrays["u"]
    alpha = _config_float(config, "alpha", positive=True)
    final_time = _config_float(config, "final_time", positive=True)
    exact = (
        np.exp(-2.0 * np.pi**2 * alpha * final_time)
        * np.sin(np.pi * x)[None, :]
        * np.sin(np.pi * y)[:, None]
    )
    denominator = float(np.linalg.norm(exact))
    if not math.isfinite(denominator) or denominator == 0:
        raise ValueError("invalid analytical reference norm")
    delta = u - exact
    relative_l2 = float(np.linalg.norm(delta) / denominator)
    analytic_max_abs = float(np.max(np.abs(delta)))
    boundary = float(
        max(
            np.max(np.abs(u[0])),
            np.max(np.abs(u[-1])),
            np.max(np.abs(u[:, 0])),
            np.max(np.abs(u[:, -1])),
        )
    )
    return {
        "schema_valid": True,
        "stored_float64": True,
        "grid_valid": True,
        "finite": True,
        "nx": len(x),
        "ny": len(y),
        "relative_l2_error": relative_l2,
        "analytic_max_abs_error": analytic_max_abs,
        "boundary_error": boundary,
    }


def _array_digest(path: Path, task: str, config: Mapping[str, Any]) -> str:
    arrays = (
        _three_body_arrays(path, config)
        if task == "three-body"
        else _heat_arrays(path, config)
    )
    digest = hashlib.sha256()
    for key in _TASK_ARRAY_KEYS[task]:
        array = np.ascontiguousarray(arrays[key])
        digest.update(key.encode("utf-8"))
        digest.update(array.dtype.str.encode("ascii"))
        digest.update(json.dumps(array.shape).encode("ascii"))
        digest.update(array.tobytes(order="C"))
    return digest.hexdigest()


def _reported_metrics(path: Path, run: EvaluationRun) -> tuple[dict[str, Any], str]:
    expected_stat = _fresh_regular_file_stat(path, run)
    if expected_stat is None:
        return {}, "metrics.json is absent, stale, or not a regular file"
    if expected_stat.st_size > 10 * 1024 * 1024:
        return {}, "metrics.json exceeds the 10 MiB evaluator limit"
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
        try:
            actual_stat = os.fstat(fd)
            if (
                not stat.S_ISREG(actual_stat.st_mode)
                or actual_stat.st_dev != expected_stat.st_dev
                or actual_stat.st_ino != expected_stat.st_ino
            ):
                return {}, "metrics.json changed while being opened"
            with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as handle:
                loaded = json.load(handle)
        finally:
            os.close(fd)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {}, str(exc)
    if not isinstance(loaded, dict):
        return {}, "metrics.json must contain an object"
    return loaded, ""


def _walk_scalars(value: Any, prefix: str = ""):
    if isinstance(value, Mapping):
        for key, child in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            yield from _walk_scalars(child, path)
    elif isinstance(value, (str, int, float, bool)):
        yield prefix, value


def _reported_numeric(reported: Mapping[str, Any], required_tokens: Sequence[str]) -> float | None:
    for path, value in _walk_scalars(reported):
        lowered = path.lower()
        if all(token in lowered for token in required_tokens):
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                candidate = float(value)
                if math.isfinite(candidate):
                    return candidate
    return None


def _reported_bool(reported: Mapping[str, Any], required_token: str) -> bool | None:
    for path, value in _walk_scalars(reported):
        if required_token in path.lower() and isinstance(value, bool):
            return value
    return None


def _validate_receipts(
    evaluator_runs: Sequence[EvaluationRun],
    authoritative_config_sha256: str,
) -> tuple[EvaluationRun, EvaluationRun]:
    if len(evaluator_runs) != 2:
        raise ValueError("corrected evaluation requires exactly two evaluator-owned run receipts")
    first, second = evaluator_runs
    if first.output_dir.resolve(strict=False) == second.output_dir.resolve(strict=False):
        raise ValueError("evaluator-owned executions must use distinct output directories")
    for index, run in enumerate((first, second), start=1):
        if run.started_at_ns <= 0 or run.finished_at_ns < run.started_at_ns:
            raise ValueError(f"evaluator run {index} has an invalid wall-clock receipt")
        try:
            output_dir = Path(run.output_dir)
            if output_dir.is_symlink() or not stat.S_ISDIR(output_dir.lstat().st_mode):
                raise ValueError(f"evaluator run {index} output directory is not a real directory")
            if output_dir.resolve(strict=True) != output_dir.absolute():
                raise ValueError(f"evaluator run {index} output path traverses a symlink")
        except OSError as exc:
            raise ValueError(f"evaluator run {index} output directory is unavailable: {exc}") from exc
        if run.authoritative_config_sha256 != authoritative_config_sha256:
            raise ValueError(
                f"evaluator run {index} authoritative config hash does not match the current host config"
            )
    return first, second


def _fresh_regular_file_stat(path: Path, run: EvaluationRun) -> os.stat_result | None:
    try:
        file_stat = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(file_stat.st_mode):
        return None
    if (
        file_stat.st_size > 0
        and run.started_at_ns - _FRESHNESS_SLOP_NS
        <= file_stat.st_mtime_ns
        <= run.finished_at_ns + _FRESHNESS_SLOP_NS
    ):
        return file_stat
    return None


def _file_is_fresh(path: Path, run: EvaluationRun) -> bool:
    return _fresh_regular_file_stat(path, run) is not None


def _sha256_fresh_regular_file(path: Path, run: EvaluationRun) -> str | None:
    """Hash one fresh regular artifact without following its final path component."""
    expected_stat = _fresh_regular_file_stat(path, run)
    if expected_stat is None:
        return None
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    digest = hashlib.sha256()
    try:
        actual_stat = os.fstat(fd)
        if (
            not stat.S_ISREG(actual_stat.st_mode)
            or actual_stat.st_dev != expected_stat.st_dev
            or actual_stat.st_ino != expected_stat.st_ino
        ):
            return None
        with os.fdopen(fd, "rb", closefd=False) as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    finally:
        os.close(fd)
    return digest.hexdigest()


def _fresh_regular_prefix(path: Path, run: EvaluationRun, size: int = 32) -> bytes | None:
    expected_stat = _fresh_regular_file_stat(path, run)
    if expected_stat is None:
        return None
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        actual_stat = os.fstat(fd)
        if (
            not stat.S_ISREG(actual_stat.st_mode)
            or actual_stat.st_dev != expected_stat.st_dev
            or actual_stat.st_ino != expected_stat.st_ino
        ):
            return None
        return os.read(fd, size)
    finally:
        os.close(fd)


def _media_artifact_valid(path: Path, run: EvaluationRun) -> bool:
    prefix = _fresh_regular_prefix(path, run)
    if prefix is None:
        return False
    suffix = path.suffix.lower()
    if suffix == ".png":
        return prefix.startswith(b"\x89PNG\r\n\x1a\n")
    if suffix == ".mp4":
        return len(prefix) >= 8 and prefix[4:8] == b"ftyp"
    return True


def _candidate_cuda_verified(run: EvaluationRun) -> bool:
    return bool(run.candidate_cuda_verified and str(run.candidate_binding).strip())


def evaluate(
    run_id: str,
    workspace: Path,
    exit_code: int,
    gpu_evidence: dict | None = None,
    *,
    evaluator_runs: Sequence[EvaluationRun] | None = None,
) -> RunResult:
    """Score two fresh evaluator-owned executions of a candidate deliverable.

    The legacy ``gpu_evidence`` argument remains source-compatible with the current
    orchestrator but is intentionally ignored for gates. The corrected cohort must execute
    ``run.sh`` twice after the agent exits and pass two ``EvaluationRun`` receipts. For each
    execution the orchestrator must create a distinct output directory that did not previously
    exist, sample ``time.time_ns()`` around ``./run.sh config.json <output_dir>``, and produce a
    run-specific external CUDA binding (for example container-id + exec-id + host PID). It must
    not reuse the agent-authored ``workspace/output`` directory or one CUDA receipt for both
    executions. The authoritative config is read from ``workspace.parent/config.json`` (the
    host-side copy the candidate cannot edit), never from candidate-writable
    ``workspace/config.json``. Both evaluator executions must receive that same host file via a
    read-only mount or copy whose hash the orchestrator records.
    """

    try:
        task = _task_from_run_id(run_id)
        authoritative_config = workspace.parent / "config.json"
        config = _read_config(authoritative_config)
        authoritative_config_sha256 = sha256_file(authoritative_config)
        first, second = _validate_receipts(
            tuple(evaluator_runs or ()),
            authoritative_config_sha256,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return RunResult(run_id, "failed", exit_code, error=f"evaluator precondition failed: {exc}")

    first_output = Path(first.output_dir)
    second_output = Path(second.output_dir)
    data_name = _TASK_DATA_FILE[task]
    first_data = first_output / data_name
    second_data = second_output / data_name

    metrics: dict[str, float | str | bool] = {
        "independent/evaluator_owned_runs": 2,
        "independent/authoritative_config_sha256": authoritative_config_sha256,
        "independent/agent_exit_code": exit_code,
        "independent/legacy_gpu_evidence_ignored": bool(gpu_evidence),
        "independent/manufactured_solution_warning": (
            "Analytical agreement validates the declared error threshold but cannot by itself "
            "prove the numerical method, convergence study, or CPU/GPU parity."
        ),
    }
    reported, reported_error = _reported_metrics(first_output / "metrics.json", first)
    metrics["diagnostic/cpu_gpu_parity_verified"] = False
    metrics["diagnostic/ensemble_size_verified"] = False
    if reported_error:
        metrics["diagnostic/reported_metrics_error"] = reported_error
    reported_parity = _reported_numeric(reported, ("cpu", "parity"))
    if reported_parity is not None:
        metrics["diagnostic/agent_reported_cpu_gpu_parity_error"] = reported_parity
    reported_ensemble = _reported_numeric(reported, ("ensemble", "size"))
    if reported_ensemble is not None:
        metrics["diagnostic/agent_reported_ensemble_size"] = reported_ensemble
    reported_determinism = _reported_bool(reported, "determin")
    if reported_determinism is not None:
        metrics["diagnostic/agent_reported_determinism"] = reported_determinism
        metrics["diagnostic/agent_reported_determinism_used_for_gate"] = False

    primary_completed = first.exit_code == 0
    repeat_completed = second.exit_code == 0
    primary_data_fresh = primary_completed and _file_is_fresh(first_data, first)
    repeat_data_fresh = repeat_completed and _file_is_fresh(second_data, second)
    metrics["independent/run1_exit_code"] = first.exit_code
    metrics["independent/run2_exit_code"] = second.exit_code
    metrics["independent/run1_data_fresh"] = primary_data_fresh
    metrics["independent/run2_data_fresh"] = repeat_data_fresh

    independent: dict[str, float | bool | int] = {}
    if primary_data_fresh:
        try:
            independent = (
                _three_body_metrics(first_data, config)
                if task == "three-body"
                else _heat_metrics(first_data, config)
            )
            metrics.update({f"independent/{key}": value for key, value in independent.items()})
        except Exception as exc:  # evaluator reports a typed gate failure, not a traceback
            metrics["independent/numerical_error"] = str(exc)
    else:
        metrics["independent/numerical_error"] = "primary data output is absent, empty, stale, or run.sh failed"

    if task == "three-body":
        numerical = (
            bool(independent.get("schema_valid"))
            and bool(independent.get("stored_float64"))
            and bool(independent.get("finite"))
            and float(independent.get("rms_state_error", math.inf)) <= 1e-8
            and float(independent.get("energy_drift", math.inf)) <= 1e-9
            and float(independent.get("momentum_drift", math.inf)) <= 1e-10
        )
    else:
        numerical = (
            bool(independent.get("schema_valid"))
            and bool(independent.get("stored_float64"))
            and bool(independent.get("grid_valid"))
            and bool(independent.get("finite"))
            and float(independent.get("relative_l2_error", math.inf)) <= 1e-5
            and float(independent.get("boundary_error", math.inf)) <= 1e-10
        )

    reproducible = False
    if primary_data_fresh and repeat_data_fresh:
        try:
            first_digest = _array_digest(first_data, task, config)
            second_digest = _array_digest(second_data, task, config)
            reproducible = first_digest == second_digest
            metrics["independent/run1_array_digest"] = first_digest
            metrics["independent/run2_array_digest"] = second_digest
            metrics["independent/arrays_bitwise_identical"] = reproducible
        except Exception as exc:
            metrics["independent/determinism_error"] = str(exc)
    else:
        metrics["independent/determinism_error"] = "two successful fresh data outputs are required"

    candidate_bindings_distinct = (
        bool(str(first.candidate_binding).strip())
        and bool(str(second.candidate_binding).strip())
        and str(first.candidate_binding) != str(second.candidate_binding)
    )
    cuda = (
        primary_completed
        and repeat_completed
        and _candidate_cuda_verified(first)
        and _candidate_cuda_verified(second)
        and candidate_bindings_distinct
    )
    metrics["orchestrator_candidate_cuda_run1_verified"] = _candidate_cuda_verified(first)
    metrics["orchestrator_candidate_cuda_run2_verified"] = _candidate_cuda_verified(second)
    metrics["orchestrator_candidate_binding_run1"] = str(first.candidate_binding)
    metrics["orchestrator_candidate_binding_run2"] = str(second.candidate_binding)
    metrics["orchestrator_candidate_bindings_distinct"] = candidate_bindings_distinct
    peak_values = []
    for run in (first, second):
        evidence = run.gpu_evidence or {}
        value = evidence.get("peak_candidate_process_memory_mib")
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)):
            peak_values.append(float(value))
    metrics["orchestrator_peak_candidate_gpu_memory_mib"] = max(peak_values, default=0.0)

    artifact_paths = [first_output / name for name in _TASK_ARTIFACTS[task]]
    artifacts_ok = primary_completed and not reported_error and all(
        _media_artifact_valid(path, first) for path in artifact_paths
    )
    gates = {
        "numerical": bool(numerical),
        "cuda": bool(cuda),
        "reproducibility": bool(reproducible),
        "artifacts": bool(artifacts_ok),
    }
    score = sum(WEIGHTS[name] for name, gate_passed in gates.items() if gate_passed)
    artifacts: dict[str, str] = {}
    for path in artifact_paths:
        artifact_hash = _sha256_fresh_regular_file(path, first)
        if artifact_hash is not None:
            artifacts[path.name] = artifact_hash
    passed = score >= 80 and all(gates.values())
    return RunResult(
        run_id,
        "finished",
        exit_code,
        score,
        passed,
        gates,
        metrics=metrics,
        artifacts=artifacts,
    )

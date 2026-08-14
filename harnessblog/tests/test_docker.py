from pathlib import Path

import pytest

from harnessblog import docker
from harnessblog.models import RunSpec


class _FakeProcess:
    def __init__(self, *args, **kwargs):
        self.returncode = 0
        self._polls = 0

    def poll(self):
        self._polls += 1
        return None if self._polls == 1 else self.returncode

    def wait(self):
        return self.returncode

    def kill(self):
        self.returncode = -9


def test_execute_binds_gpu_evidence_to_exact_container_pid(monkeypatch):
    monkeypatch.setattr(docker, "_selected_gpu_uuid", lambda selector: "GPU-selected")
    calls = 0

    def container_id(name):
        nonlocal calls
        calls += 1
        return "container-exact-id" if calls == 2 else ""

    monkeypatch.setattr(docker, "_container_id", container_id)
    monkeypatch.setattr(docker, "_container_host_pids", lambda name: {101, 202})
    monkeypatch.setattr(docker, "_gpu_processes", lambda selector: {202: ("solver", 321), 303: ("other", 999)})
    monkeypatch.setattr(docker.subprocess, "Popen", _FakeProcess)
    monkeypatch.setattr(docker.time, "sleep", lambda seconds: None)

    result = docker.execute(
        ["docker", "run", "--name", "razzh-harnessblog-test", "image"],
        10,
        container_name="razzh-harnessblog-test",
        gpu_selector="3",
        image="sha256:image",
        poll_interval=0.02,
    )
    assert result.exit_code == 0
    assert result.gpu["container_id"] == "container-exact-id"
    assert result.gpu["gpu_uuid"] == "GPU-selected"
    assert result.gpu["candidate_cuda_verified"] is True
    observed = result.gpu["observed_candidate_processes"]
    assert len(observed) == 1
    assert observed[0]["pid"] == 202
    assert observed[0]["process_name"] == "solver"
    assert observed[0]["peak_memory_mib"] == 321
    assert result.gpu["container_removed"] is True


def test_execute_refuses_cuda_verification_without_captured_container_id(monkeypatch):
    monkeypatch.setattr(docker, "_selected_gpu_uuid", lambda selector: "GPU-selected")
    monkeypatch.setattr(docker, "_container_id", lambda name: "")
    monkeypatch.setattr(docker, "_container_host_pids", lambda name: {202})
    monkeypatch.setattr(docker, "_gpu_processes", lambda selector: {202: ("solver", 321)})
    monkeypatch.setattr(docker.subprocess, "Popen", _FakeProcess)
    monkeypatch.setattr(docker.time, "sleep", lambda seconds: None)

    result = docker.execute(
        ["docker", "run", "--name", "razzh-harnessblog-test", "image"],
        10,
        container_name="razzh-harnessblog-test",
        gpu_selector="3",
        image="sha256:image",
        poll_interval=0.02,
    )
    assert result.gpu["candidate_cuda_verified"] is False


def test_gpu_admission_requires_resolved_idle_selected_gpu(monkeypatch):
    monkeypatch.setattr(docker, "_selected_gpu_uuid", lambda selector: "GPU-selected")
    monkeypatch.setattr(docker, "_query_gpu_processes", lambda selector: (True, {}))
    free = docker.gpu_admission_snapshot("3")
    assert free["gpu_uuid"] == "GPU-selected"
    assert free["allowed"] is True

    monkeypatch.setattr(docker, "_query_gpu_processes", lambda selector: (True, {77: ("tenant", 2048)}))
    busy = docker.gpu_admission_snapshot("3")
    assert busy["allowed"] is False
    assert busy["compute_processes"] == [{
        "pid": 77,
        "process_name": "tenant",
        "used_memory_mib": 2048,
    }]

    monkeypatch.setattr(docker, "_selected_gpu_uuid", lambda selector: "")
    with pytest.raises(RuntimeError, match="did not resolve"):
        docker.gpu_admission_snapshot("3")

    monkeypatch.setattr(docker, "_selected_gpu_uuid", lambda selector: "GPU-selected")
    monkeypatch.setattr(docker, "_query_gpu_processes", lambda selector: (False, {}))
    with pytest.raises(RuntimeError, match="query failed"):
        docker.gpu_admission_snapshot("3")


def _spec() -> RunSpec:
    return RunSpec(
        campaign_id="corrected",
        run_id="three-body--ouroboros--gpt-5.6-sol--r1",
        task="three-body",
        harness="ouroboros",
        model="openai/gpt-5.6-sol",
        seed=20260812,
        image="sha256:image",
        prompt_hash="abc",
        gpu="GPU-selected",
    )


def test_candidate_command_isolates_two_host_owned_outputs(tmp_path: Path):
    run_dir = tmp_path / "run"
    workspace = run_dir / "workspace"
    output = run_dir / "evaluator" / "run-1"
    workspace.mkdir(parents=True)
    output.mkdir(parents=True)
    (run_dir / "config.json").write_text("{}", encoding="utf-8")

    command = docker.candidate_command(
        _spec(),
        run_dir,
        output,
        container_name="razzh-harnessblog-evaluator-test",
    )
    rendered = " ".join(command)
    assert f"{workspace.resolve()}:/workspace:ro" in rendered
    assert f"{output.resolve()}:/output:rw" in rendered
    assert f"{workspace.resolve()}:/workspace:rw" not in rendered
    assert "--user 0:0" in rendered
    assert "./run.sh /run/config.json /output" in rendered


def test_candidate_command_rejects_workspace_owned_output(tmp_path: Path):
    run_dir = tmp_path / "run"
    workspace = run_dir / "workspace"
    output = workspace / "output"
    output.mkdir(parents=True)
    (run_dir / "evaluator").mkdir(parents=True)
    (run_dir / "config.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="host evaluator root"):
        docker.candidate_command(
            _spec(),
            run_dir,
            output,
            container_name="razzh-harnessblog-evaluator-test",
        )

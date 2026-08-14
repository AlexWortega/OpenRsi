from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from .models import RunSpec


@dataclass
class ProcessOutput:
    exit_code: int
    stdout: str
    stderr: str
    gpu: dict[str, object]
    started_at_ns: int
    finished_at_ns: int


def unique_container_name(spec: RunSpec, phase: str) -> str:
    # One immutable attempt is admitted per run id.  Deterministic names let
    # the external watcher preregister exact containers; an orphan with the
    # same name makes docker fail closed instead of being silently replaced.
    nonce = f"{spec.campaign_id}/{spec.run_id}/{phase}"
    digest = hashlib.sha256(nonce.encode("utf-8")).hexdigest()[:16]
    clean_phase = "".join(ch if ch.isalnum() else "-" for ch in phase.lower()).strip("-")[:24]
    return f"razzh-harnessblog-{clean_phase or 'run'}-{digest}"


def docker_command(
    spec: RunSpec,
    run_dir: Path,
    adapter_command: list[str],
    *,
    container_name: str | None = None,
) -> list[str]:
    workspace = run_dir / "workspace"
    home = run_dir / "home"
    workspace.mkdir(parents=True, exist_ok=True)
    home.mkdir(parents=True, exist_ok=True)
    proxy = os.getenv("OPENROUTER_PROXY_URL")
    if spec.harness == "pi" and proxy:
        pi_dir = home / ".pi" / "agent"
        pi_dir.mkdir(parents=True, exist_ok=True)
        (pi_dir / "models.json").write_text(json.dumps({
            "providers": {"openrouter": {
                "baseUrl": f"{proxy}/v1",
                "apiKey": "$OPENROUTER_API_KEY",
            }}
        }), encoding="utf-8")
    provider_env = []
    if spec.harness != "ouroboros":
        token = os.environ.get("RUN_PROXY_TOKEN", "run-scoped-token")
        provider_env = [
            "-e", f"OPENROUTER_API_KEY={token}",
            "-e", f"OPENAI_API_KEY={token}",
            "-e", "ANTHROPIC_API_KEY=", "-e", f"ANTHROPIC_AUTH_TOKEN={token}",
            "-e", f"ANTHROPIC_DEFAULT_OPUS_MODEL={spec.model}",
            "-e", f"ANTHROPIC_DEFAULT_SONNET_MODEL={spec.model}",
            "-e", f"ANTHROPIC_DEFAULT_HAIKU_MODEL={spec.model}",
            "-e", f"CLAUDE_CODE_SUBAGENT_MODEL={spec.model}",
        ]
    container_user = "0:0" if spec.harness == "ouroboros" else f"{os.getuid()}:{os.getgid()}"
    cmd = [
        "docker", "run", "--rm", "--init",
        "--name", container_name or unique_container_name(spec, "agent"),
        "--gpus", f"device={spec.gpu}",
        "--network", "bridge" if spec.harness == "ouroboros" else "host",
        "--cpus", "16", "--memory", "64g", "--pids-limit", "4096",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        # This campaign is admitted only on the owner's rootless daemon.  In a
        # rootless user namespace container uid 0 maps to the invoking host uid;
        # passing the host uid here would instead map to an unrelated subordinate
        # uid and make the host-owned bind mounts unwritable.
        "--user", container_user, "--workdir", "/workspace",
        "-e", "HOME=/home/agent",
        *provider_env,
        "-v", f"{workspace.resolve()}:/workspace:rw",
        "-v", f"{home.resolve()}:/home/agent:rw",
        "-v", f"{(run_dir / 'prompt.md').resolve()}:/run/prompt.md:ro",
        spec.image,
        *adapter_command,
    ]
    if proxy and spec.harness != "ouroboros":
        # Adapter-specific skins are configured by the image entrypoint from this common base.
        insert = cmd.index(spec.image)
        cmd[insert:insert] = [
            "-e", f"OPENAI_BASE_URL={proxy}/v1",
            "-e", f"OPENROUTER_BASE_URL={proxy}/v1",
            "-e", f"ANTHROPIC_BASE_URL={proxy}",
        ]
    return cmd


def candidate_command(
    spec: RunSpec,
    run_dir: Path,
    output_dir: Path,
    *,
    container_name: str,
) -> list[str]:
    """Run only the candidate deliverable, without model credentials or network."""
    workspace = (run_dir / "workspace").resolve(strict=True)
    evaluator_root = (run_dir / "evaluator").resolve(strict=True)
    if output_dir.is_symlink() or not output_dir.is_dir():
        raise ValueError("candidate output directory must be a real host-owned directory")
    resolved_output = output_dir.resolve(strict=True)
    try:
        resolved_output.relative_to(evaluator_root)
    except ValueError as exc:
        raise ValueError("candidate output directory must be inside the host evaluator root") from exc
    container_user = "0:0" if spec.harness == "ouroboros" else f"{os.getuid()}:{os.getgid()}"
    return [
        "docker", "run", "--rm", "--init", "--name", container_name,
        "--gpus", f"device={spec.gpu}", "--network", "none",
        "--cpus", "16", "--memory", "64g", "--pids-limit", "4096",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--user", container_user, "--workdir", "/workspace",
        "-e", "HOME=/tmp/harnessblog-home",
        "-v", f"{workspace}:/workspace:ro",
        "-v", f"{resolved_output}:/output:rw",
        "-v", f"{(run_dir / 'config.json').resolve()}:/run/config.json:ro",
        spec.image,
        "sh", "-lc", "exec ./run.sh /run/config.json /output",
    ]


def _selected_gpu_uuid(selector: str) -> str:
    result = subprocess.run(
        ["nvidia-smi", f"--id={selector}", "--query-gpu=uuid", "--format=csv,noheader,nounits"],
        text=True,
        capture_output=True,
        check=False,
    )
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    return lines[0] if result.returncode == 0 and len(lines) == 1 and lines[0].startswith("GPU-") else ""


def _container_host_pids(container_name: str) -> set[int]:
    result = subprocess.run(
        ["docker", "top", container_name, "-eo", "pid"],
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        return set()
    pids: set[int] = set()
    for line in result.stdout.splitlines()[1:]:
        try:
            pids.add(int(line.strip().split()[0]))
        except (ValueError, IndexError):
            continue
    return pids


def _query_gpu_processes(selector: str) -> tuple[bool, dict[int, tuple[str, int]]]:
    result = subprocess.run(
        [
            "nvidia-smi", f"--id={selector}",
            "--query-compute-apps=pid,process_name,used_memory",
            "--format=csv,noheader,nounits",
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    rows: dict[int, tuple[str, int]] = {}
    if result.returncode != 0:
        return False, rows
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        parts = [part.strip() for part in line.rsplit(",", 2)]
        if len(parts) != 3:
            return False, {}
        try:
            rows[int(parts[0])] = (parts[1], int(parts[2]))
        except ValueError:
            return False, {}
    return True, rows


def _gpu_processes(selector: str) -> dict[int, tuple[str, int]]:
    ok, rows = _query_gpu_processes(selector)
    return rows if ok else {}


def _container_id(container_name: str) -> str:
    result = subprocess.run(
        ["docker", "inspect", "--format", "{{.Id}}", container_name],
        text=True,
        capture_output=True,
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def _cleanup_exact_container(container_name: str, expected_id: str) -> bool:
    """Remove only the exact container this invocation observed.

    A deterministic name alone is not enough authority to remove a container on
    a shared host.  The immutable container id is the binding; a different id is
    left untouched and reported as a failed cleanup postcondition.
    """
    current = _container_id(container_name)
    if not current:
        return True
    if not expected_id or current != expected_id:
        return False
    subprocess.run(
        ["docker", "kill", container_name],
        text=True,
        capture_output=True,
        check=False,
    )
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if not _container_id(container_name):
            return True
        time.sleep(0.05)
    subprocess.run(
        ["docker", "rm", "-f", container_name],
        text=True,
        capture_output=True,
        check=False,
    )
    return not _container_id(container_name)


def _wait_container_absent(container_name: str, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        if not _container_id(container_name):
            return True
        time.sleep(0.05)
    return not _container_id(container_name)


def gpu_admission_snapshot(selector: str) -> dict[str, object]:
    """Fail-closed last-moment admission fact for one selected physical GPU."""
    gpu_uuid = _selected_gpu_uuid(selector)
    if not gpu_uuid:
        raise RuntimeError(f"selected GPU {selector!r} did not resolve to an exact UUID")
    process_query_ok, processes = _query_gpu_processes(selector)
    if not process_query_ok:
        raise RuntimeError(f"selected GPU {selector!r} compute-process query failed")
    rows = [
        {
            "pid": pid,
            "process_name": process_name,
            "used_memory_mib": memory_mib,
        }
        for pid, (process_name, memory_mib) in sorted(processes.items())
    ]
    return {
        "captured_at_ns": time.time_ns(),
        "gpu_selector": selector,
        "gpu_uuid": gpu_uuid,
        "compute_processes": rows,
        "allowed": not rows,
    }


def execute(
    cmd: list[str],
    timeout: int,
    *,
    container_name: str,
    gpu_selector: str,
    image: str,
    poll_interval: float = 0.5,
) -> ProcessOutput:
    """Execute one exact named container and bind CUDA evidence to its host PIDs."""
    if _container_id(container_name):
        raise RuntimeError(f"exact container name already exists: {container_name}")
    gpu_uuid = _selected_gpu_uuid(gpu_selector)
    if not gpu_uuid:
        raise RuntimeError(f"selected GPU {gpu_selector!r} no longer resolves to an exact UUID")
    observed: dict[int, dict[str, object]] = {}
    peak_memory = 0
    captured_container_id = ""
    started_at_ns = time.time_ns()
    with tempfile.TemporaryFile(mode="w+") as stdout, tempfile.TemporaryFile(mode="w+") as stderr:
        proc = subprocess.Popen(cmd, text=True, stdout=stdout, stderr=stderr)
        deadline = time.monotonic() + timeout
        exit_code = 124
        timed_out = False
        try:
            while proc.poll() is None:
                captured_container_id = captured_container_id or _container_id(container_name)
                host_pids = _container_host_pids(container_name)
                gpu_processes = _gpu_processes(gpu_selector)
                sampled_at = time.time_ns()
                for pid in sorted(host_pids.intersection(gpu_processes)):
                    process_name, memory_mib = gpu_processes[pid]
                    peak_memory = max(peak_memory, memory_mib)
                    record = observed.setdefault(pid, {
                        "pid": pid,
                        "process_name": process_name,
                        "peak_memory_mib": memory_mib,
                        "first_seen_at_ns": sampled_at,
                        "last_seen_at_ns": sampled_at,
                    })
                    record["peak_memory_mib"] = max(int(record["peak_memory_mib"]), memory_mib)
                    record["last_seen_at_ns"] = sampled_at
                if time.monotonic() >= deadline:
                    timed_out = True
                    captured_container_id = captured_container_id or _container_id(container_name)
                    if not _cleanup_exact_container(container_name, captured_container_id):
                        raise RuntimeError("timed-out exact container could not be removed safely")
                    proc.kill()
                    stderr.write("\ntimeout\n")
                    break
                time.sleep(max(0.02, poll_interval))
            else:
                exit_code = int(proc.returncode)
            proc.wait()
        except BaseException:
            captured_container_id = captured_container_id or _container_id(container_name)
            _cleanup_exact_container(container_name, captured_container_id)
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            raise
        container_removed = _wait_container_absent(container_name)
        if not container_removed:
            if not _cleanup_exact_container(container_name, captured_container_id):
                raise RuntimeError("exact container remained after docker client exit")
            container_removed = True
        finished_at_ns = time.time_ns()
        stdout.seek(0); stderr.seek(0)
        evidence: dict[str, object] = {
            "container_name": container_name,
            "container_id": captured_container_id,
            "image": image,
            "gpu_selector": gpu_selector,
            "gpu_uuid": gpu_uuid,
            "observed_candidate_processes": [observed[pid] for pid in sorted(observed)],
            "candidate_cuda_verified": bool(gpu_uuid and captured_container_id and observed),
            "timed_out": timed_out,
            "container_removed": container_removed,
            "peak_candidate_process_memory_mib": peak_memory,
            "started_at_ns": started_at_ns,
            "finished_at_ns": finished_at_ns,
        }
        return ProcessOutput(
            exit_code,
            stdout.read(),
            stderr.read(),
            evidence,
            started_at_ns,
            finished_at_ns,
        )

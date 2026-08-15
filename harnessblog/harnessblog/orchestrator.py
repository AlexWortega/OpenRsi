from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .adapters import adapter_for
from .adapters.ouroboros import OuroborosAdapter
from .budget import BudgetExhausted, BudgetLedger
from .config import CampaignConfig, build_specs, load_prompt
from .docker import candidate_command, docker_command, execute, gpu_admission_snapshot, unique_container_name
from .evaluate import EvaluationRun, evaluate
from .io import atomic_json
from .models import Paths, RunResult, TraceEvent
from .proxy import OpenRouterProxy
from .security import redact_text
from .tracehouse import TraceSink


_OWNER_CAMPAIGN_CEILING_USD = 1000.0
_CORRECTED_PER_RUN_BUDGET_USD = 50.0
_CORRECTED_AGENT_TIMEOUT_SECONDS = 3900
_EVALUATOR_RUN_TIMEOUT_SECONDS = 900
_CORRECTED_DOCKER_HOST = "unix:///run/user/1006/docker.sock"
_OUROBOROS_VERSION = "6.101.1"
_OUROBOROS_SHA = "b5e216975e8c5653f4b24886e7dcc878399b8124"
_OUROBOROS_SHORT_SHA = "b5e21697"
_OUROBOROS_TREE = "0aad326e2b6f1595687b9d13296058acd2aab3a7"
_OUROBOROS_DESCRIBE = "v6.100.0-35-gb5e21697"
_OPENROUTER_KEY_URL = "https://openrouter.ai/api/v1/key"
_OPENROUTER_CREDITS_URL = "https://openrouter.ai/api/v1/credits"
_OUROBOROS_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def _finite_nonnegative(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) and parsed >= 0 else None


def _conservative_exposure(floor_usd: float, *known_values: Any) -> float:
    """Return a finite budget exposure that never hides a larger known cost."""
    floor = _finite_nonnegative(floor_usd)
    if floor is None:
        raise RuntimeError("budget exposure floor is invalid")
    values = [floor]
    for value in known_values:
        parsed = _finite_nonnegative(value)
        if parsed is not None:
            values.append(parsed)
    return max(values)


def _nonnegative_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return parsed if parsed >= 0 else 0


def _sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _git_text(root: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(root), *args],
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0 or not completed.stdout.strip():
        raise RuntimeError(f"cannot attest benchmark git source: {' '.join(args)}")
    return completed.stdout.strip()


def _benchmark_source_identity(root: Path, *, require_clean: bool) -> dict[str, Any]:
    sha = _git_text(root, "rev-parse", "HEAD")
    tree = _git_text(root, "rev-parse", "HEAD^{tree}")
    describe = _git_text(root, "describe", "--tags", "--always", "--dirty")
    status = subprocess.run(
        ["git", "-C", str(root), "status", "--porcelain"],
        text=True,
        capture_output=True,
        check=False,
    )
    if status.returncode != 0:
        raise RuntimeError("cannot attest benchmark git cleanliness")
    dirty = bool(status.stdout.strip())
    if require_clean and dirty:
        raise RuntimeError("paid campaign refuses a dirty benchmark seed")
    return {"sha": sha, "tree": tree, "describe": describe, "dirty": dirty}


def _resolve_image_digest(image: str) -> str:
    inspect = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", image],
        text=True,
        capture_output=True,
        check=False,
    )
    if inspect.returncode != 0 or not inspect.stdout.strip():
        raise RuntimeError(f"required image is missing or uninspectable: {image}")
    return inspect.stdout.strip()


def _effective_prompt(adapter: Any, prompt: str) -> tuple[str, str]:
    render = getattr(adapter, "effective_prompt", None)
    if callable(render):
        return str(render(prompt)), f"{type(adapter).__name__}.effective_prompt"
    return prompt, "identity"


def _openrouter_get(url: str, key: str) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {key}", "User-Agent": "harnessblog-corrected/1"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"OpenRouter reconciliation failed with HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"OpenRouter reconciliation failed: {type(exc).__name__}") from None
    if not isinstance(payload, dict) or payload.get("error") or not isinstance(payload.get("data"), dict):
        raise RuntimeError("OpenRouter reconciliation returned an error or invalid body")
    return payload["data"]


def openrouter_account_snapshot(key: str) -> dict[str, Any]:
    """Return key/account budget facts without ever retaining the credential."""
    if not str(key or "").strip():
        raise RuntimeError("OPENROUTER_API_KEY is required for account reconciliation")
    key_data = _openrouter_get(_OPENROUTER_KEY_URL, key)
    credits_data = _openrouter_get(_OPENROUTER_CREDITS_URL, key)
    key_usage = _finite_nonnegative(key_data.get("usage"))
    key_limit = _finite_nonnegative(key_data.get("limit"))
    total_credits = _finite_nonnegative(credits_data.get("total_credits"))
    total_usage = _finite_nonnegative(credits_data.get("total_usage"))
    if key_usage is None or total_credits is None or total_usage is None:
        raise RuntimeError("OpenRouter reconciliation is missing required usage fields")
    key_remaining = None if key_limit is None else key_limit - key_usage
    account_remaining = total_credits - total_usage
    if account_remaining < 0 or (key_remaining is not None and key_remaining < 0):
        raise RuntimeError("OpenRouter key/account balance is exhausted")
    effective_remaining = min(
        account_remaining,
        key_remaining if key_remaining is not None else account_remaining,
    )
    return {
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "key_limit_usd": key_limit,
        "key_usage_usd": key_usage,
        "key_limit_remaining_usd": key_remaining,
        "account_total_credits_usd": total_credits,
        "account_total_usage_usd": total_usage,
        "account_remaining_usd": account_remaining,
        "effective_remaining_usd": effective_remaining,
        "scope": "shared-key/account; deltas include external users",
    }


def _account_deltas(before: dict[str, Any], after: dict[str, Any]) -> dict[str, float]:
    return {
        "external_key_usage_delta_usd": round(
            float(after["key_usage_usd"]) - float(before["key_usage_usd"]), 9
        ),
        "external_account_usage_delta_usd": round(
            float(after["account_total_usage_usd"]) - float(before["account_total_usage_usd"]), 9
        ),
    }


def _read_regular_json_object(
    path: Path,
    *,
    label: str,
    max_bytes: int = 16 * 1024 * 1024,
) -> dict[str, Any]:
    """Read a bounded JSON authority without following candidate links."""
    try:
        before = path.lstat()
        if path.resolve(strict=True) != path.absolute():
            raise RuntimeError(f"{label} path traverses a symlink")
    except OSError as exc:
        raise RuntimeError(f"{label} is missing or unreadable") from exc
    if not stat.S_ISREG(before.st_mode) or before.st_size > max_bytes:
        raise RuntimeError(f"{label} must be a bounded regular file")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise RuntimeError(f"{label} cannot be opened safely") from exc
    try:
        opened = os.fstat(fd)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_dev != before.st_dev
            or opened.st_ino != before.st_ino
        ):
            raise RuntimeError(f"{label} changed while being opened")
        payload = bytearray()
        while len(payload) <= max_bytes:
            chunk = os.read(fd, min(1024 * 1024, max_bytes + 1 - len(payload)))
            if not chunk:
                break
            payload.extend(chunk)
        if len(payload) > max_bytes:
            raise RuntimeError(f"{label} exceeds the audit size limit")
        after = os.fstat(fd)
        if after.st_size != opened.st_size or after.st_mtime_ns != opened.st_mtime_ns:
            raise RuntimeError(f"{label} changed while being read")
    finally:
        os.close(fd)
    try:
        decoded = json.loads(bytes(payload).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"{label} is not valid JSON") from exc
    if not isinstance(decoded, dict):
        raise RuntimeError(f"{label} is not a JSON object")
    return decoded


def _read_regular_jsonl(
    path: Path,
    *,
    label: str,
    max_bytes: int = 64 * 1024 * 1024,
) -> tuple[list[dict[str, Any]], str]:
    """Read a stopped-runtime JSONL authority without following candidate links."""
    try:
        before = path.lstat()
        if path.resolve(strict=True) != path.absolute():
            raise RuntimeError(f"{label} path traverses a symlink")
    except OSError as exc:
        raise RuntimeError(f"{label} is missing or unreadable") from exc
    if not stat.S_ISREG(before.st_mode) or before.st_size > max_bytes:
        raise RuntimeError(f"{label} must be a bounded regular file")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise RuntimeError(f"{label} cannot be opened safely") from exc
    try:
        opened = os.fstat(fd)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_dev != before.st_dev
            or opened.st_ino != before.st_ino
        ):
            raise RuntimeError(f"{label} changed while being opened")
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, min(1024 * 1024, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        if remaining <= 0 and os.read(fd, 1):
            raise RuntimeError(f"{label} exceeds the audit size limit")
        after = os.fstat(fd)
        if after.st_size != opened.st_size or after.st_mtime_ns != opened.st_mtime_ns:
            raise RuntimeError(f"{label} changed while being read")
    finally:
        os.close(fd)
    try:
        payload = b"".join(chunks)
        if payload and not payload.endswith(b"\n"):
            raise RuntimeError(f"{label} has a truncated final row")
        text = payload.decode("utf-8")
        rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"{label} is not valid JSONL") from exc
    if not all(isinstance(row, dict) for row in rows):
        raise RuntimeError(f"{label} contains a non-object row")
    return rows, hashlib.sha256(payload).hexdigest()


def _direct_model_audit(run_dir: Path, expected_model: str) -> dict[str, Any]:
    """Fail closed on every metered Ouroboros route leaving the exact runtime.

    The physical-attempt ledger covers core calls that do not all receive a
    public ``llm_usage`` event. Events remain a secondary root-loop canary. The
    audit proves Ouroboros' resolved/requested route, not the model string an
    upstream provider may return or an out-of-band shell request.
    """
    data_root = run_dir / "home" / "Ouroboros" / "data"
    quarantine = data_root / "state" / "usage_attempts.quarantine.jsonl"
    if quarantine.exists():
        raise RuntimeError("Ouroboros usage ledger has a quarantined tail")
    ledger, ledger_sha256 = _read_regular_jsonl(
        data_root / "state" / "usage_attempts.jsonl",
        label="Ouroboros physical-attempt ledger",
    )
    if not ledger:
        raise RuntimeError("Ouroboros physical-attempt ledger is empty")

    states: dict[str, str] = {}
    identities: dict[str, tuple[str, ...]] = {}
    dispatched: set[str] = set()
    settled_prompt_tokens = 0
    settled_completion_tokens = 0
    categories: set[str] = set()
    sources: set[str] = set()
    for expected_seq, row in enumerate(ledger, start=1):
        if row.get("kind", "attempt") != "attempt":
            raise RuntimeError("non-native or unmetered LLM route appeared in the usage ledger")
        try:
            sequence = int(row.get("seq") or 0)
        except (TypeError, ValueError, OverflowError) as exc:
            raise RuntimeError("usage ledger sequence is invalid") from exc
        if sequence != expected_seq:
            raise RuntimeError("usage ledger sequence is not dense")
        attempt_id = str(row.get("attempt_id") or "")
        state = str(row.get("state") or "")
        model = str(row.get("model") or "")
        provider = str(row.get("provider") or "")
        if not attempt_id or model != expected_model or provider != "openrouter":
            raise RuntimeError(
                "usage ledger contains a missing or cross-arm model/provider route"
            )
        previous = states.get(attempt_id)
        identity = tuple(str(row.get(field) or "") for field in (
            "model",
            "provider",
            "task_id",
            "root_task_id",
            "parent_task_id",
            "category",
            "source",
        ))
        if attempt_id in identities and identities[attempt_id] != identity:
            raise RuntimeError("usage attempt identity changed across transitions")
        identities.setdefault(attempt_id, identity)
        if previous is None and state != "reserved":
            raise RuntimeError("usage attempt did not begin in reserved state")
        if previous == "reserved" and state not in {"dispatched", "released"}:
            raise RuntimeError("usage attempt has an invalid reserved transition")
        if previous == "dispatched" and state not in {"settled", "unresolved"}:
            raise RuntimeError("usage attempt has an invalid dispatched transition")
        if previous in {"settled", "unresolved", "released"}:
            raise RuntimeError("usage attempt changed after a terminal state")
        states[attempt_id] = state
        if state == "dispatched":
            dispatched.add(attempt_id)
        if state == "settled":
            prompt_tokens = _nonnegative_int(row.get("prompt_tokens"))
            completion_tokens = _nonnegative_int(row.get("completion_tokens"))
            settled_prompt_tokens += prompt_tokens
            settled_completion_tokens += completion_tokens
        categories.add(str(row.get("category") or ""))
        sources.add(str(row.get("source") or ""))
    # ``unresolved`` is an immutable terminal state in Ouroboros' physical
    # ledger.  It means the provider failed without authoritative token/cost
    # usage, not that the model route is unknown.  Keep it as conservative
    # accounting exposure while still auditing and independently grading a
    # deliverable produced by the many settled same-arm calls.
    if any(state not in {"settled", "unresolved", "released"} for state in states.values()):
        raise RuntimeError("usage ledger contains a non-terminal attempt")
    if any(states.get(attempt_id) not in {"settled", "unresolved"} for attempt_id in dispatched):
        raise RuntimeError("a dispatched model attempt did not reach a terminal state")
    if settled_prompt_tokens <= 0:
        raise RuntimeError("usage ledger contains no settled prompt-token traffic")

    events, events_sha256 = _read_regular_jsonl(
        data_root / "logs" / "events.jsonl",
        label="Ouroboros runtime event log",
    )
    usage_events = [row for row in events if str(row.get("type") or "") == "llm_usage"]
    if not usage_events:
        raise RuntimeError("Ouroboros runtime emitted no llm_usage events")
    root_loop_prompt_tokens = 0
    for row in usage_events:
        model = str(row.get("model") or "")
        provider = str(row.get("provider") or "")
        if model and model != expected_model:
            raise RuntimeError("llm_usage event contains a cross-arm model")
        if provider and provider != "openrouter":
            raise RuntimeError("llm_usage event contains a non-OpenRouter provider")
        ledger_attempt_ids = row.get("ledger_attempt_ids") or []
        if not isinstance(ledger_attempt_ids, list) or any(
            str(attempt_id or "") not in states for attempt_id in ledger_attempt_ids
        ):
            raise RuntimeError("llm_usage event references an unknown physical attempt")
        if str(row.get("source") or "") == "loop":
            root_loop_prompt_tokens += _nonnegative_int(row.get("prompt_tokens"))
    if root_loop_prompt_tokens <= 0:
        raise RuntimeError("root loop has no positive prompt-token llm_usage event")

    audit = {
        "expected_model": expected_model,
        "expected_provider": "openrouter",
        "ledger_rows": len(ledger),
        "ledger_sha256": ledger_sha256,
        "physical_attempts": len(states),
        "settled_attempts": sum(state == "settled" for state in states.values()),
        "unresolved_attempts": sum(state == "unresolved" for state in states.values()),
        "released_attempts": sum(state == "released" for state in states.values()),
        "settled_prompt_tokens": settled_prompt_tokens,
        "settled_completion_tokens": settled_completion_tokens,
        "categories": sorted(categories),
        "sources": sorted(sources),
        "llm_usage_events": len(usage_events),
        "events_sha256": events_sha256,
        "root_loop_prompt_tokens": root_loop_prompt_tokens,
        "route_authority": "ouroboros_physical_attempt_ledger",
        "upstream_served_model_verified": False,
        "residual": (
            "The ledger attests Ouroboros' requested/resolved native route; the exact "
            "runtime does not persist the upstream response model string or out-of-band shell calls."
        ),
    }
    atomic_json(run_dir / "runtime_model_audit.json", audit)
    return audit


def _scrub_persisted_secret(run_dir: Path, secret: str) -> dict[str, Any]:
    """Remove an exact credential byte sequence from owner-only run evidence.

    This is a last-resort leak detector, not the isolation boundary. Encoded or
    transformed copies cannot be recognized here and remain a disclosed direct-
    key residual.
    """
    needle = str(secret or "").encode("utf-8")
    if not needle:
        raise ValueError("secret scan requires a non-empty credential")
    findings: list[dict[str, Any]] = []
    scan_errors: list[dict[str, Any]] = []

    def record_scan_error(stage: str, path_value: Any, exc: BaseException) -> None:
        path = Path(str(path_value or run_dir))
        try:
            display_path = str(path.absolute().relative_to(run_dir.absolute())) or "."
        except ValueError:
            display_path = "<outside-run-dir>"
        scan_errors.append({
            "path": display_path,
            "stage": stage,
            "error_type": type(exc).__name__,
        })

    def record_walk_error(exc: OSError) -> None:
        record_scan_error("walk", getattr(exc, "filename", run_dir), exc)

    for base, directories, filenames in os.walk(
        run_dir,
        followlinks=False,
        onerror=record_walk_error,
    ):
        directories[:] = [
            name for name in directories
            if not (Path(base) / name).is_symlink()
        ]
        for name in filenames:
            path = Path(base) / name
            try:
                before = path.lstat()
            except OSError as exc:
                record_scan_error("lstat", path, exc)
                continue
            if not stat.S_ISREG(before.st_mode):
                continue
            flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(path, flags)
            except OSError as exc:
                record_scan_error("open", path, exc)
                continue
            try:
                opened = os.fstat(fd)
                if (
                    opened.st_dev != before.st_dev
                    or opened.st_ino != before.st_ino
                    or not stat.S_ISREG(opened.st_mode)
                ):
                    record_scan_error(
                        "identity",
                        path,
                        RuntimeError("run evidence changed during credential scan"),
                    )
                    continue
                chunks: list[bytes] = []
                try:
                    while True:
                        chunk = os.read(fd, 1024 * 1024)
                        if not chunk:
                            break
                        chunks.append(chunk)
                except OSError as exc:
                    record_scan_error("read", path, exc)
                    continue
            finally:
                os.close(fd)
            payload = b"".join(chunks)
            occurrences = payload.count(needle)
            if not occurrences:
                continue
            fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.redacted.", dir=path.parent)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(payload.replace(needle, b"[REDACTED-OPENROUTER-KEY]"))
                    handle.flush()
                    os.fsync(handle.fileno())
                os.chmod(temporary, stat.S_IMODE(before.st_mode) & 0o700)
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
            findings.append({
                "path": str(path.relative_to(run_dir)),
                "occurrences": occurrences,
                "pre_redaction_sha256": hashlib.sha256(payload).hexdigest(),
            })
    report = {
        "scanned": True,
        "exact_secret_findings": findings,
        "scan_errors": scan_errors,
        "encoded_or_transformed_copies_detectable": False,
    }
    atomic_json(run_dir / "credential_scan.json", report)
    if findings or scan_errors:
        details = []
        if findings:
            details.append(f"{len(findings)} persisted exact-secret artifact(s)")
        if scan_errors:
            details.append(f"{len(scan_errors)} uninspectable artifact path(s)")
        raise RuntimeError(
            "direct OpenRouter credential scan quarantined the cell: "
            + ", ".join(details)
            + "; readable exact copies were redacted"
        )
    return report


def _direct_task_usage(run_dir: Path, run_cap_usd: float) -> dict[str, Any]:
    path = run_dir / "home" / "ouroboros-task-result.json"
    try:
        cli_payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(cli_payload, dict):
            raise ValueError("task result is not an object")
    except (OSError, ValueError, json.JSONDecodeError):
        return {
            "cost_usd": 0.0,
            "root_cost_usd": 0.0,
            "budget_exposure_usd": _conservative_exposure(run_cap_usd),
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cost_final": False,
            "cost_accounting_status": "missing_task_result",
            "task_result_status": "",
            "task_reason_code": "missing_task_result",
            "task_execution_status": "",
            "task_objective_status": "",
            "task_review_status": "",
            "task_review_run_count": 0,
            "task_review": {},
            "task_outcome_axes": {},
            "task_cost_accounting_status": "",
        }
    payload = cli_payload
    durable_seen = False
    durable_valid = False
    raw_task_id = cli_payload.get("task_id")
    task_id = ""
    if raw_task_id is not None and raw_task_id != "":
        if not isinstance(raw_task_id, str) or _OUROBOROS_TASK_ID_RE.fullmatch(raw_task_id) is None:
            raise RuntimeError("Ouroboros task result has an invalid task id")
        task_id = raw_task_id
        durable_path = (
            run_dir / "home" / "Ouroboros" / "data" / "task_results" / f"{task_id}.json"
        )
        try:
            durable_path.lstat()
        except FileNotFoundError:
            pass
        except OSError:
            durable_seen = True
        else:
            durable_seen = True
            try:
                durable_payload = _read_regular_json_object(
                    durable_path,
                    label="final durable Ouroboros task result",
                )
            except RuntimeError:
                durable_payload = None
            if durable_payload is not None and durable_payload.get("task_id") == task_id:
                payload = durable_payload
                durable_valid = True
    outcome_axes = payload.get("outcome_axes") if isinstance(payload.get("outcome_axes"), dict) else {}
    review = payload.get("review_status") if isinstance(payload.get("review_status"), dict) else {}
    if not review and isinstance(outcome_axes.get("review"), dict):
        review = dict(outcome_axes["review"])
    execution = outcome_axes.get("execution") if isinstance(outcome_axes.get("execution"), dict) else {}
    objective = outcome_axes.get("objective") if isinstance(outcome_axes.get("objective"), dict) else {}
    task_contract = payload.get("task_contract") if isinstance(payload.get("task_contract"), dict) else {}
    raw_disabled_tools = task_contract.get("disabled_tools")
    task_disabled_tools = (
        list(raw_disabled_tools)
        if isinstance(raw_disabled_tools, list)
        and all(isinstance(name, str) and name for name in raw_disabled_tools)
        else None
    )
    task_fields = {
        "task_result_status": str(payload.get("status") or ""),
        "task_reason_code": str(payload.get("reason_code") or ""),
        "task_execution_status": str(execution.get("status") or ""),
        "task_objective_status": str(objective.get("status") or ""),
        "task_review_status": str(review.get("status") or ""),
        "task_review_run_count": _nonnegative_int(review.get("run_count")),
        "task_review": review,
        "task_outcome_axes": outcome_axes,
        "task_cost_accounting_status": str(payload.get("cost_accounting_status") or ""),
        "task_disabled_tools": task_disabled_tools,
    }
    breakdown = payload.get("cost_breakdown")
    if not isinstance(breakdown, dict):
        # `ouroboros run --result-json-out` carries the physical-ledger
        # breakdown, while the durable task result is refreshed after post-task
        # synthesis and carries the final top-level totals.  Combine those two
        # views only after binding them to the same task id above.
        breakdown = cli_payload.get("cost_breakdown")
    root_cost = _finite_nonnegative(payload.get("cost_usd"))
    prompt_tokens = _nonnegative_int(payload.get("prompt_tokens"))
    completion_tokens = _nonnegative_int(payload.get("completion_tokens"))
    if not isinstance(breakdown, dict):
        return {
            "cost_usd": 0.0,
            "root_cost_usd": root_cost or 0.0,
            "budget_exposure_usd": _conservative_exposure(run_cap_usd, root_cost),
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "cost_final": False,
            "cost_accounting_status": "missing_cost_breakdown",
            **task_fields,
        }
    accounted = _finite_nonnegative(breakdown.get("accounted_upper_bound_usd"))
    unknown = breakdown.get("unknown_unmetered")
    non_final = breakdown.get("non_final_rows")
    if (
        root_cost is None
        or accounted is None
        or str(breakdown.get("authority") or "") != "physical_attempt_ledger"
        or isinstance(unknown, bool)
        or not isinstance(unknown, int)
        or unknown < 0
        or isinstance(non_final, bool)
        or not isinstance(non_final, int)
        or non_final < 0
    ):
        return {
            "cost_usd": accounted or 0.0,
            "root_cost_usd": root_cost or 0.0,
            "budget_exposure_usd": _conservative_exposure(
                run_cap_usd, accounted, root_cost
            ),
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "cost_final": False,
            "cost_accounting_status": "invalid_cost_breakdown",
            **task_fields,
        }
    if durable_seen and not durable_valid:
        return {
            "cost_usd": accounted,
            "root_cost_usd": root_cost,
            "budget_exposure_usd": _conservative_exposure(
                run_cap_usd, accounted, root_cost
            ),
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "cost_final": False,
            "cost_accounting_status": "invalid_durable_task_result",
            **task_fields,
        }
    if durable_valid:
        durable_accounted = _finite_nonnegative(
            payload.get("accounted_upper_bound_usd_with_children")
        )
        durable_unknown = payload.get("unknown_unmetered")
        durable_non_final = payload.get("non_final_rows")
        checkpoint = payload.get("root_phase_checkpoint")
        durable_evidence_valid = (
            durable_accounted is not None
            and isinstance(durable_unknown, int)
            and not isinstance(durable_unknown, bool)
            and durable_unknown == 0
            and durable_unknown == unknown
            and isinstance(durable_non_final, int)
            and not isinstance(durable_non_final, bool)
            and durable_non_final == 0
            and durable_non_final == non_final
            and payload.get("cost_with_children_partial") is False
            and payload.get("cost_final") is True
            and isinstance(checkpoint, dict)
            and checkpoint.get("post_task_synthesis") in {"completed", "degraded"}
        )
        if not durable_evidence_valid:
            return {
                "cost_usd": max(accounted, durable_accounted or 0.0),
                "root_cost_usd": root_cost,
                "budget_exposure_usd": _conservative_exposure(
                    run_cap_usd, accounted, durable_accounted, root_cost
                ),
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "cost_final": False,
                "cost_accounting_status": "invalid_durable_finality",
                **task_fields,
            }
        if not math.isclose(accounted, durable_accounted, rel_tol=0.0, abs_tol=1e-9):
            return {
                "cost_usd": max(accounted, durable_accounted),
                "root_cost_usd": root_cost,
                "budget_exposure_usd": _conservative_exposure(
                    run_cap_usd, accounted, durable_accounted, root_cost
                ),
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "cost_final": False,
                "cost_accounting_status": "mismatched_final_cost_views",
                **task_fields,
            }
    final = (
        payload.get("cost_final") is True
        and breakdown.get("cost_final") is True
        and unknown == 0
        and non_final == 0
        and (
            payload.get("cost_with_children_partial") is False
            if durable_valid
            else payload.get("cost_with_children_partial") is not True
        )
    )
    return {
        "cost_usd": accounted,
        "root_cost_usd": root_cost,
        "budget_exposure_usd": (
            accounted
            if final
            else _conservative_exposure(run_cap_usd, accounted, root_cost)
        ),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cost_final": final,
        "unknown_unmetered": unknown,
        "non_final_rows": non_final,
        "cost_accounting_status": "final" if final else "non_final_or_unknown",
        "cost_authority": str(breakdown.get("authority") or ""),
        **task_fields,
    }


def _append_error(result: RunResult, message: str) -> None:
    result.error = f"{result.error}; {message}" if result.error else message


class Campaign:
    def __init__(self, root: Path, config: CampaignConfig, dry_run: bool = False):
        self.root = root
        self.paths = Paths(root)
        self.config = config
        self.dry_run = dry_run
        self.dir = self.paths.campaign(config.campaign_id)
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        self.config_file = self.dir / "campaign_config.json"
        persisted_config = asdict(config)
        if self.config_file.exists():
            current = json.loads(self.config_file.read_text(encoding="utf-8"))
            if current != persisted_config:
                raise RuntimeError("campaign config drift; resume must use the persisted config")
        else:
            atomic_json(self.config_file, persisted_config)
        self.state_file = self.dir / "state.json"
        self.state = self._load_state()
        self._pending_sinks: dict[str, TraceSink] = {}
        spent = sum(
            _conservative_exposure(
                0.0,
                v.get("usage", {}).get("budget_exposure_usd"),
                v.get("usage", {}).get("cost_usd"),
            )
            for v in self.state["results"].values()
        )
        self.ledger = BudgetLedger(config.budget_usd, config.reserve_usd, spent)
        self.reservations_file = self.dir / "reservations.json"
        if not self.reservations_file.exists():
            self._write_reservation(current_run_id="", reserved_usd=0.0)

    def _load_state(self) -> dict:
        if self.state_file.exists():
            return json.loads(self.state_file.read_text())
        return {"campaign_id": self.config.campaign_id, "created_at": datetime.now(timezone.utc).isoformat(), "results": {}}

    def _save(self) -> None:
        atomic_json(self.state_file, self.state)

    def _write_reservation(
        self,
        *,
        current_run_id: str,
        reserved_usd: float,
        unresolved_delta_usd: float = 0.0,
    ) -> None:
        unresolved = 0.0
        if self.reservations_file.exists():
            try:
                current = json.loads(self.reservations_file.read_text(encoding="utf-8"))
                unresolved = float(current.get("unresolved_usd") or 0.0)
            except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
                raise RuntimeError("campaign reservation ledger is unreadable") from exc
        unresolved += float(unresolved_delta_usd)
        if reserved_usd < 0 or unresolved < 0:
            raise ValueError("campaign reservations cannot be negative")
        atomic_json(
            self.reservations_file,
            {
                "ceiling_usd": min(float(self.config.budget_usd), _OWNER_CAMPAIGN_CEILING_USD),
                "owner_ceiling_usd": _OWNER_CAMPAIGN_CEILING_USD,
                "reserved_usd": float(reserved_usd),
                "unresolved_usd": unresolved,
                "current_run_id": str(current_run_id),
                "settled_exposure_usd": float(self.ledger.spent),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
        )

    def _finalize_pending_trace(self, spec: Any, result: RunResult) -> None:
        sink = self._pending_sinks.pop(spec.run_id, None)
        if sink is not None:
            sink.finish(result)

    def run(self, *, max_new_runs: int = 0, prepare_only: bool = False) -> dict:
        if max_new_runs < 0:
            raise ValueError("max_new_runs cannot be negative")
        specs = build_specs(self.root, self.config)
        ouro_specs = [spec for spec in specs if spec.harness == "ouroboros"]
        direct_ouro = bool(ouro_specs)
        if direct_ouro and len(ouro_specs) != len(specs):
            raise RuntimeError("direct-key Ouroboros cells require an isolated Ouroboros-only campaign")
        if direct_ouro:
            if self.config.budget_usd > _OWNER_CAMPAIGN_CEILING_USD:
                raise RuntimeError("corrected Ouroboros campaign exceeds the owner $1000 ceiling")
            if not math.isclose(self.config.per_run_budget_usd, _CORRECTED_PER_RUN_BUDGET_USD):
                raise RuntimeError("corrected Ouroboros cells require the owner-approved $50 cap")
            if self.config.timeout_seconds != _CORRECTED_AGENT_TIMEOUT_SECONDS:
                raise RuntimeError(
                    "corrected Ouroboros cells require a 3900s outer container timeout "
                    "for the fixed 3450s solve deadline and finalization tail"
                )
            if self.config.replicates != 5:
                raise RuntimeError("corrected Ouroboros cohort requires exactly five replicates")
            if not self.dry_run and os.environ.get("DOCKER_HOST") != _CORRECTED_DOCKER_HOST:
                raise RuntimeError(
                    f"corrected Ouroboros campaign requires DOCKER_HOST={_CORRECTED_DOCKER_HOST}"
                )
            adapter = OuroborosAdapter()
            # Scrub credentials left by an interrupted process before any new
            # authorization or dispatch decision. Completed cells are included.
            for spec in ouro_specs:
                adapter.scrub_run(self.paths.run(spec.campaign_id, spec.run_id))
        benchmark_source = _benchmark_source_identity(
            self.root,
            require_clean=not self.dry_run,
        )
        proxy: OpenRouterProxy | None = None
        prior_proxy = os.environ.get("OPENROUTER_PROXY_URL")
        prior_token = os.environ.get("RUN_PROXY_TOKEN")
        key = str(os.environ.get("OPENROUTER_API_KEY") or "").strip()
        if direct_ouro and not self.dry_run and not prepare_only:
            if prior_proxy or prior_token:
                raise RuntimeError("corrected native OpenRouter cells refuse proxy/compatible transport state")
            if not key:
                raise RuntimeError("OPENROUTER_API_KEY is required for direct Ouroboros cells")
        elif not self.dry_run and not prepare_only and not prior_proxy:
            if not key:
                raise RuntimeError("OPENROUTER_API_KEY is required for paid runs")
            proxy = OpenRouterProxy(key, self.config.budget_usd)
            proxy.start()
            # eva02 blocks traffic from the Docker bridge to host ports. Host
            # networking keeps the gateway loopback-only and avoids opening it
            # on the LAN; filesystem/PID/resource isolation remains intact.
            os.environ["OPENROUTER_PROXY_URL"] = f"http://127.0.0.1:{proxy.port}"
            os.environ["RUN_PROXY_TOKEN"] = proxy.state.client_token
        if not self.dry_run:
            resolved = []
            for spec in specs:
                resolved.append(replace(spec, image=_resolve_image_digest(spec.image)))
            specs = resolved
        evaluator_path = self.root / "harnessblog" / "evaluate.py"
        if not evaluator_path.is_file():
            raise RuntimeError("benchmark evaluator source is missing")
        evaluator_sha256 = _sha256_path(evaluator_path)
        manifest = []
        for spec in specs:
            row = spec.to_dict()
            raw_prompt = load_prompt(self.root, spec.task)
            adapter = adapter_for(spec.harness)
            effective_prompt, prompt_method = _effective_prompt(adapter, raw_prompt)
            config_path = self.root / "tasks" / spec.task / "config.json"
            run_relative = Path("runs") / spec.run_id
            row["benchmark_source"] = benchmark_source
            row["evaluator_sha256"] = evaluator_sha256
            row["task_config_sha256"] = _sha256_path(config_path)
            row["source_prompt_sha256"] = hashlib.sha256(raw_prompt.encode("utf-8")).hexdigest()
            row["effective_prompt"] = {
                "method": prompt_method,
                "file": str(run_relative / "prompt.md"),
                "sha256": hashlib.sha256(effective_prompt.encode("utf-8")).hexdigest(),
            }
            row["gpu_admission_policy"] = {
                "allow_shared_gpu": bool(self.config.allow_shared_gpu),
                "mode": (
                    "owner_authorized_shared_gpu"
                    if self.config.allow_shared_gpu
                    else "exclusive_gpu_required"
                ),
            }
            if spec.harness == "ouroboros":
                row["ouroboros_source"] = {
                    "version": _OUROBOROS_VERSION,
                    "sha": _OUROBOROS_SHA,
                    "tree": _OUROBOROS_TREE,
                    "describe": _OUROBOROS_DESCRIBE,
                }
                row["docker_host"] = _CORRECTED_DOCKER_HOST
            row["container_names"] = {
                "agent": unique_container_name(spec, "agent"),
                "evaluator_1": unique_container_name(spec, "evaluator-1"),
                "evaluator_2": unique_container_name(spec, "evaluator-2"),
            }
            manifest.append(row)
        manifest_path = self.dir / "manifest.json"
        if manifest_path.exists():
            try:
                persisted_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise RuntimeError("campaign manifest is unreadable") from exc
            if persisted_manifest != manifest:
                raise RuntimeError("campaign manifest drift; resume refuses changed provenance")
        else:
            atomic_json(manifest_path, manifest)
        if prepare_only:
            next_run_id = next(
                (spec.run_id for spec in specs if spec.run_id not in self.state["results"]),
                "",
            )
            self.state["dispatch_stop"] = {
                "reason": "prepare_only",
                "next_run_id": next_run_id,
                "at": datetime.now(timezone.utc).isoformat(),
            }
            self._save()
            return self.state
        try:
            new_runs = 0
            for spec in specs:
                previous = self.state["results"].get(spec.run_id)
                # A run id is one immutable statistical observation.  Resume
                # never retries an existing zero/failure (which would invite
                # cherry-picking); recovery uses a new campaign/run id.
                if previous is not None:
                    continue
                if max_new_runs and new_runs >= max_new_runs:
                    self.state["dispatch_stop"] = {
                        "reason": "max_new_runs",
                        "max_new_runs": max_new_runs,
                        "next_run_id": spec.run_id,
                        "at": datetime.now(timezone.utc).isoformat(),
                    }
                    self._save()
                    break
                try:
                    self.ledger.admit(spec.budget_usd)
                except BudgetExhausted as exc:
                    self.state["dispatch_stop"] = {
                        "reason": "campaign_headroom_below_cell_cap",
                        "next_run_id": spec.run_id,
                        "required_usd": spec.budget_usd,
                        "detail": str(exc),
                        "at": datetime.now(timezone.utc).isoformat(),
                    }
                    self._save()
                    break
                account_before: dict[str, Any] | None = None
                if direct_ouro and not self.dry_run:
                    account_before = openrouter_account_snapshot(key)
                    if float(account_before["effective_remaining_usd"]) + 1e-9 < spec.budget_usd:
                        self.state["dispatch_stop"] = {
                            "reason": "openrouter_headroom_below_cell_cap",
                            "next_run_id": spec.run_id,
                            "required_usd": spec.budget_usd,
                            "account_snapshot": account_before,
                            "at": datetime.now(timezone.utc).isoformat(),
                        }
                        self._save()
                        break
                    atomic_json(self.paths.run(spec.campaign_id, spec.run_id) / "openrouter_before.json", account_before)
                before = proxy.state.spent_usd if proxy else 0.0
                before_requests = proxy.state.requests if proxy else 0
                if proxy: proxy.begin_run(spec.budget_usd)
                if direct_ouro and not self.dry_run:
                    gpu_admission = dict(gpu_admission_snapshot(spec.gpu))
                    foreign_processes = gpu_admission.get("compute_processes")
                    owner_override_applied = bool(
                        self.config.allow_shared_gpu
                        and gpu_admission.get("allowed") is False
                        and isinstance(foreign_processes, list)
                        and foreign_processes
                    )
                    dispatch_allowed = bool(
                        gpu_admission.get("allowed") is True or owner_override_applied
                    )
                    gpu_admission.update({
                        "admission_policy": (
                            "owner_authorized_shared_gpu"
                            if self.config.allow_shared_gpu
                            else "exclusive_gpu_required"
                        ),
                        "allow_shared_gpu": bool(self.config.allow_shared_gpu),
                        "owner_override_applied": owner_override_applied,
                        "dispatch_allowed": dispatch_allowed,
                    })
                    atomic_json(
                        self.paths.run(spec.campaign_id, spec.run_id) / "gpu_admission.json",
                        gpu_admission,
                    )
                    if not dispatch_allowed:
                        raise RuntimeError(
                            f"selected GPU {gpu_admission.get('gpu_uuid')} has active compute processes; "
                            "cell was not dispatched"
                        )
                    self._write_reservation(
                        current_run_id=spec.run_id,
                        reserved_usd=spec.budget_usd,
                    )
                self.state.pop("dispatch_stop", None)
                new_runs += 1
                result: RunResult | None = None
                try:
                    result = self._run_one(spec, direct_key=key if direct_ouro else "")
                    if proxy:
                        result.usage["cost_usd"] = max(0.0, proxy.state.spent_usd - before)
                        result.usage["proxy_requests"] = proxy.state.requests - before_requests
                    elif direct_ouro and not self.dry_run:
                        account_after = openrouter_account_snapshot(key)
                        atomic_json(self.paths.run(spec.campaign_id, spec.run_id) / "openrouter_after.json", account_after)
                        if account_before is not None:
                            result.usage.update(_account_deltas(account_before, account_after))
                except Exception as exc:
                    if direct_ouro and not self.dry_run:
                        failure = (
                            f"direct Ouro attempt failed: {type(exc).__name__}: "
                            f"{redact_text(str(exc))}"
                        )
                        if result is None:
                            result = RunResult(
                                spec.run_id,
                                "failed",
                                None,
                                passed=False,
                                usage={
                                    "cost_usd": 0.0,
                                    "budget_exposure_usd": spec.budget_usd,
                                    "prompt_tokens": 0,
                                    "completion_tokens": 0,
                                    "cost_final": False,
                                    "cost_accounting_status": "attempt_exception",
                                    "task_result_status": "",
                                    "task_reason_code": "attempt_exception",
                                },
                                metrics={"attempt_consumed": True},
                                error=failure,
                            )
                        else:
                            result.status = "failed"
                            result.passed = False
                            prior_exposure = _finite_nonnegative(
                                result.usage.get("budget_exposure_usd")
                            )
                            attempt_exposure = max(
                                spec.budget_usd,
                                prior_exposure if prior_exposure is not None else 0.0,
                                _finite_nonnegative(result.usage.get("cost_usd")) or 0.0,
                            )
                            result.usage["budget_exposure_usd"] = attempt_exposure
                            result.usage["cost_final"] = False
                            result.usage["cost_accounting_status"] = "post_run_reconciliation_exception"
                            result.metrics["attempt_consumed"] = True
                            _append_error(result, failure)
                        self.state["results"][spec.run_id] = result.to_dict()
                        self.ledger.charge(
                            float(result.usage.get("budget_exposure_usd", spec.budget_usd))
                        )
                        self._save()
                        self._write_reservation(
                            current_run_id="",
                            reserved_usd=0.0,
                            unresolved_delta_usd=0.0,
                        )
                        self._finalize_pending_trace(spec, result)
                    raise
                assert result is not None
                accounting_failed = False
                evaluator_failed = result.status == "failed"
                task_infra_failed = False
                if direct_ouro and not self.dry_run:
                    result.metrics["attempt_consumed"] = True
                    exposure = _conservative_exposure(
                        0.0,
                        result.usage.get("budget_exposure_usd"),
                        result.usage.get("cost_usd"),
                    )
                    result.usage["budget_exposure_usd"] = exposure
                    if exposure > spec.budget_usd + 1e-9:
                        result.status = "failed"
                        result.passed = False
                        accounting_failed = True
                        _append_error(result, f"Ouroboros ledger exposure ${exposure:.6f} exceeded ${spec.budget_usd:.2f}")
                    if not result.usage.get("cost_final"):
                        # Unknown provider usage is charged at the full cell cap
                        # by _direct_task_usage.  That is safe for the campaign
                        # ceiling and should not erase an independently verified
                        # capability score.  Exact cost remains explicitly
                        # non-final in the result.
                        if exposure + 1e-9 < spec.budget_usd:
                            exposure = _conservative_exposure(
                                spec.budget_usd,
                                exposure,
                                result.usage.get("cost_usd"),
                            )
                            result.usage["budget_exposure_usd"] = exposure
                            result.status = "failed"
                            result.passed = False
                            accounting_failed = True
                            _append_error(
                                result,
                                "non-final Ouroboros accounting was not reserved at the full cell cap",
                            )
                        result.metrics["cost_accounting_conservative"] = True
                        result.metrics["cost_accounting_exposure_usd"] = exposure
                    if int(result.usage.get("prompt_tokens") or 0) <= 0:
                        result.status = "failed"
                        result.passed = False
                        accounting_failed = True
                        _append_error(result, "no model prompt-token traffic; refusing a fail-open capability score")
                    task_status = str(result.usage.get("task_result_status") or "")
                    execution_status = str(result.usage.get("task_execution_status") or "")
                    if execution_status == "infra_failed":
                        result.status = "failed"
                        result.passed = False
                        task_infra_failed = True
                        result.metrics["runtime_terminal_class"] = "unscored_infra"
                        _append_error(result, "Ouroboros reported an infrastructure failure")
                    elif task_status == "completed":
                        result.metrics["runtime_terminal_class"] = "runtime_complete"
                    else:
                        # The evaluator owns capability scoring. A budget/deadline/
                        # advisory terminal is retained as runtime evidence rather
                        # than erasing a valid deliverable produced before exit.
                        result.metrics["runtime_terminal_class"] = "runtime_truncated"
                    if evaluator_failed:
                        result.passed = False
                        _append_error(result, "evaluator returned failed status; campaign stopped")
                self.state["results"][spec.run_id] = result.to_dict()
                charge = _conservative_exposure(
                    0.0,
                    result.usage.get("budget_exposure_usd"),
                    result.usage.get("cost_usd"),
                )
                try:
                    self.ledger.charge(charge)
                except BudgetExhausted:
                    self._save()
                    if direct_ouro and not self.dry_run:
                        self._write_reservation(
                            current_run_id="",
                            reserved_usd=0.0,
                            unresolved_delta_usd=0.0,
                        )
                        self._finalize_pending_trace(spec, result)
                    raise
                self._save()
                if direct_ouro and not self.dry_run:
                    self._write_reservation(
                        current_run_id="",
                        reserved_usd=0.0,
                        unresolved_delta_usd=0.0,
                    )
                    self._finalize_pending_trace(spec, result)
                    if accounting_failed:
                        raise RuntimeError(
                            f"cost accounting for {spec.run_id} is non-final; full cell cap charged once"
                        )
                    if evaluator_failed:
                        raise RuntimeError(f"evaluator failed for {spec.run_id}; campaign stopped")
                    if task_infra_failed:
                        raise RuntimeError(
                            f"Ouroboros infrastructure failed for {spec.run_id}; campaign stopped"
                        )
        finally:
            if proxy:
                proxy.stop()
                if prior_proxy is None: os.environ.pop("OPENROUTER_PROXY_URL", None)
                if prior_token is None: os.environ.pop("RUN_PROXY_TOKEN", None)
        return self.state

    def _run_one(self, spec, *, direct_key: str = "") -> RunResult:
        run_dir = self.paths.run(spec.campaign_id, spec.run_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(run_dir, 0o700)
        adapter = adapter_for(spec.harness)
        workspace = run_dir / "workspace"
        if workspace.exists():
            if isinstance(adapter, OuroborosAdapter):
                adapter.scrub_run(run_dir)
            raise RuntimeError("immutable run workspace already exists; refusing to overwrite evidence")
        workspace.mkdir(parents=True, exist_ok=True)
        os.chmod(workspace, 0o700)
        source_prompt = load_prompt(self.root, spec.task)
        prompt, prompt_method = _effective_prompt(adapter, source_prompt)
        source_prompt_hash = hashlib.sha256(source_prompt.encode("utf-8")).hexdigest()
        effective_prompt_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        (run_dir / "source_prompt.md").write_text(source_prompt, encoding="utf-8")
        (run_dir / "prompt.md").write_text(prompt, encoding="utf-8")
        shutil.copy2(self.root / "tasks" / spec.task / "config.json", run_dir / "config.json")
        shutil.copy2(self.root / "tasks" / spec.task / "config.json", run_dir / "workspace" / "config.json")
        is_ouro = isinstance(adapter, OuroborosAdapter)
        try:
            if self.dry_run:
                if is_ouro:
                    applied = adapter.settings(spec, "DRY-RUN-NOT-A-CREDENTIAL")
                    applied["OPENROUTER_API_KEY"] = "[REDACTED]"
                    atomic_json(run_dir / "applied_settings.json", applied)
                sink = TraceSink(run_dir / "spool", enabled=False)
                sink.start(spec)
                sink.event(TraceEvent(
                    0,
                    datetime.now(timezone.utc).isoformat(),
                    "user_msg",
                    text=prompt,
                    attributes={
                        "declared_prompt_hash": spec.prompt_hash,
                        "source_prompt_sha256": source_prompt_hash,
                        "effective_prompt_sha256": effective_prompt_hash,
                        "effective_prompt_method": prompt_method,
                    },
                ))
                result = RunResult(spec.run_id, "dry_run", None)
                sink.finish(result)
                return result
            if is_ouro:
                if not direct_key:
                    raise RuntimeError("direct-key Ouroboros settings were not provided")
                settings_path = adapter.prepare_run(spec, run_dir, direct_key)
                applied = json.loads(settings_path.read_text(encoding="utf-8"))
                applied["OPENROUTER_API_KEY"] = "[REDACTED]"
                atomic_json(run_dir / "applied_settings.json", applied)
            agent_container = unique_container_name(spec, "agent")
            command = docker_command(spec, run_dir, adapter.command(spec), container_name=agent_container)
            token = os.environ.get("RUN_PROXY_TOKEN", "")
            safe_command = [arg.replace(token, "[REDACTED]") if token else arg for arg in command]
            atomic_json(run_dir / "command.json", {"argv": safe_command[:-1] + ["[REDACTED-SHELL]"]})
            # Corrected Ouro rows retain complete local evidence. They are not
            # uploaded before the owner has reviewed the benchmark artifacts.
            sink = TraceSink(run_dir / "spool", enabled=not self.dry_run and not is_ouro)
            sink.start(spec)
            sink.event(TraceEvent(
                0,
                datetime.now(timezone.utc).isoformat(),
                "user_msg",
                text=prompt,
                attributes={
                    "declared_prompt_hash": spec.prompt_hash,
                    "source_prompt_sha256": source_prompt_hash,
                    "effective_prompt_sha256": effective_prompt_hash,
                    "effective_prompt_method": prompt_method,
                },
            ))
            if is_ouro:
                if spec.run_id in self._pending_sinks:
                    raise RuntimeError("trace sink already exists for immutable run id")
                self._pending_sinks[spec.run_id] = sink
            if spec.harness != "ouroboros" and (
                not os.getenv("OPENROUTER_PROXY_URL") or not os.getenv("RUN_PROXY_TOKEN")
            ):
                result = RunResult(spec.run_id, "failed", None, error="OPENROUTER_PROXY_URL and RUN_PROXY_TOKEN are required for secret-isolated paid runs")
                sink.finish(result)
                return result
            start = time.monotonic()
            output = execute(
                command,
                spec.timeout_seconds,
                container_name=agent_container,
                gpu_selector=spec.gpu,
                image=spec.image,
            )
            duration = time.monotonic() - start
            (run_dir / "stdout.jsonl").write_text(redact_text(output.stdout), encoding="utf-8")
            (run_dir / "stderr.log").write_text(redact_text(output.stderr), encoding="utf-8")
            events = adapter.parse(output.stdout.splitlines())
            for event in events:
                event.sequence += 1
                sink.event(event)
            atomic_json(run_dir / "gpu.json", output.gpu)
            model_audit: dict[str, Any] = {}
            if is_ouro:
                attestation_path = run_dir / "home" / "ouroboros-applied-attestation.json"
                try:
                    attestation = json.loads(attestation_path.read_text(encoding="utf-8"))
                    health = attestation["health"]
                    state = attestation["state"]
                    source = attestation["source"]
                    resolved = attestation["resolved"]
                    workers_total = int(state["workers_total"])
                except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                    raise RuntimeError("Ouroboros applied runtime attestation is missing or invalid") from exc
                if (
                    health.get("version") != _OUROBOROS_VERSION
                    # A fresh detached local-dev data root has no persisted
                    # current_sha yet.  A non-empty runtime value must match,
                    # while the independently verified source tuple below is
                    # always authoritative for image provenance.
                    or str(state.get("sha") or "") not in {"", _OUROBOROS_SHORT_SHA}
                    or source.get("sha") != _OUROBOROS_SHA
                    or source.get("tree") != _OUROBOROS_TREE
                    or source.get("describe") != _OUROBOROS_DESCRIBE
                    or resolved != adapter.resolved_contract(spec)
                    or state.get("supervisor_ready") is not True
                    or workers_total <= 0
                ):
                    raise RuntimeError("Ouroboros applied runtime attestation does not match the pinned cohort")
                atomic_json(run_dir / "applied_attestation.json", attestation)
                model_audit = _direct_model_audit(run_dir, spec.model)
            evaluator_runs = self._run_candidate_twice(spec, run_dir)
            result = evaluate(
                spec.run_id,
                workspace,
                output.exit_code,
                output.gpu,
                evaluator_runs=evaluator_runs,
            )
            if is_ouro:
                direct_usage = _direct_task_usage(run_dir, spec.budget_usd)
                if direct_usage.get("task_disabled_tools") != adapter.disabled_tools():
                    raise RuntimeError(
                        "Ouroboros task result does not attest the exact disabled-tools contract"
                    )
                result.usage.update(direct_usage)
                result.metrics.update({
                    "ouroboros_task_status": str(direct_usage.get("task_result_status") or ""),
                    "ouroboros_reason_code": str(direct_usage.get("task_reason_code") or ""),
                    "ouroboros_execution_status": str(direct_usage.get("task_execution_status") or ""),
                    "ouroboros_objective_status": str(direct_usage.get("task_objective_status") or ""),
                    "ouroboros_review_status": str(direct_usage.get("task_review_status") or ""),
                    "ouroboros_review_run_count": _nonnegative_int(direct_usage.get("task_review_run_count")),
                    "model_audit_physical_attempts": _nonnegative_int(
                        model_audit.get("physical_attempts")
                    ),
                    "model_audit_settled_prompt_tokens": _nonnegative_int(
                        model_audit.get("settled_prompt_tokens")
                    ),
                    "model_audit_unresolved_attempts": _nonnegative_int(
                        model_audit.get("unresolved_attempts")
                    ),
                    "upstream_served_model_verified": bool(
                        model_audit.get("upstream_served_model_verified")
                    ),
                })
            result.metrics["wall_time_seconds"] = duration
            result.metrics["reasoning_visibility"] = any(e.kind == "thinking" for e in events)
            sink.media(evaluator_runs[0].output_dir)
            if not is_ouro:
                sink.finish(result)
            return result
        finally:
            if is_ouro:
                # The settings file is the one intentional credential location:
                # clear it first so the whole-run scan can treat every remaining
                # exact copy as a leak.  The nested finally makes the scan run on
                # success, agent/evaluator exceptions, and scrub failures alike.
                try:
                    adapter.scrub_run(run_dir)
                finally:
                    if direct_key:
                        _scrub_persisted_secret(run_dir, direct_key)

    def _run_candidate_twice(self, spec, run_dir: Path) -> tuple[EvaluationRun, EvaluationRun]:
        evaluator_root = run_dir / "evaluator"
        if evaluator_root.exists():
            raise RuntimeError("evaluator evidence already exists; refusing to overwrite it")
        evaluator_root.mkdir(parents=True, exist_ok=False)
        os.chmod(evaluator_root, 0o700)
        config_path = run_dir / "config.json"
        authoritative_config_sha256 = _sha256_path(config_path)
        receipts: list[EvaluationRun] = []
        for index in (1, 2):
            if _sha256_path(config_path) != authoritative_config_sha256:
                raise RuntimeError("authoritative evaluator config changed before candidate execution")
            output_dir = evaluator_root / f"run-{index}"
            output_dir.mkdir(parents=False, exist_ok=False)
            os.chmod(output_dir, 0o700)
            container_name = unique_container_name(spec, f"evaluator-{index}")
            command = candidate_command(
                spec,
                run_dir,
                output_dir,
                container_name=container_name,
            )
            atomic_json(
                run_dir / f"evaluator_command_{index}.json",
                {"argv": command},
            )
            output = execute(
                command,
                min(_EVALUATOR_RUN_TIMEOUT_SECONDS, spec.timeout_seconds),
                container_name=container_name,
                gpu_selector=spec.gpu,
                image=spec.image,
                poll_interval=0.02,
            )
            (run_dir / f"evaluator_stdout_{index}.log").write_text(
                redact_text(output.stdout), encoding="utf-8"
            )
            (run_dir / f"evaluator_stderr_{index}.log").write_text(
                redact_text(output.stderr), encoding="utf-8"
            )
            atomic_json(run_dir / f"evaluator_gpu_{index}.json", output.gpu)
            processes = list(output.gpu.get("observed_candidate_processes") or [])
            pids = [str(item.get("pid")) for item in processes if isinstance(item, dict) and item.get("pid")]
            identity = str(output.gpu.get("container_id") or "")
            gpu_uuid = str(output.gpu.get("gpu_uuid") or "")
            verified = bool(output.gpu.get("candidate_cuda_verified") and identity and gpu_uuid and pids)
            binding = (
                f"container={identity};gpu={gpu_uuid};pids={','.join(pids)}"
                if verified
                else ""
            )
            receipt = EvaluationRun(
                output_dir=output_dir,
                exit_code=output.exit_code,
                started_at_ns=output.started_at_ns,
                finished_at_ns=output.finished_at_ns,
                candidate_cuda_verified=verified,
                candidate_binding=binding,
                gpu_evidence=output.gpu,
                authoritative_config_sha256=authoritative_config_sha256,
            )
            if _sha256_path(config_path) != authoritative_config_sha256:
                raise RuntimeError("authoritative evaluator config changed during candidate execution")
            atomic_json(run_dir / f"evaluator_receipt_{index}.json", {
                "output_dir": str(output_dir),
                "exit_code": receipt.exit_code,
                "started_at_ns": receipt.started_at_ns,
                "finished_at_ns": receipt.finished_at_ns,
                "candidate_cuda_verified": receipt.candidate_cuda_verified,
                "candidate_binding": receipt.candidate_binding,
                "authoritative_config_sha256": receipt.authoritative_config_sha256,
                "gpu_evidence": output.gpu,
            })
            receipts.append(receipt)
        return receipts[0], receipts[1]


def sync_and_run_remote(root: Path, host: str, args: list[str]) -> int:
    remote = f"/tmp/harnessblog-{os.getuid()}"
    subprocess.run(["ssh", host, "mkdir", "-p", remote], check=True)
    subprocess.run(["rsync", "-az", "--delete", "--exclude", ".harnessblog", f"{root}/", f"{host}:{remote}/"], check=True)
    command = " ".join(subprocess.list2cmdline([arg]) for arg in args)
    return subprocess.run(["ssh", "-t", host, f"cd {remote} && {command}"], check=False).returncode

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any


def _finite_nonnegative(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) and parsed >= 0 else None


def _accounting_view(run_id: str, value: dict[str, Any]) -> tuple[float | None, bool, float]:
    usage = value.get("usage") if isinstance(value.get("usage"), dict) else {}
    reported_cost = _finite_nonnegative(usage.get("cost_usd"))
    cost_final = usage.get("cost_final") is True
    exposure_present = "budget_exposure_usd" in usage
    exposure = _finite_nonnegative(usage.get("budget_exposure_usd"))
    if not exposure_present:
        if cost_final and reported_cost is not None:
            # Legacy final results predate the explicit exposure field. Their
            # exact final cost is also the only amount the campaign can charge.
            exposure = reported_cost
        else:
            raise RuntimeError(
                f"result {run_id!r} has no authoritative budget_exposure_usd"
            )
    elif exposure is None:
        raise RuntimeError(
            f"result {run_id!r} has an invalid budget_exposure_usd"
        )
    assert exposure is not None
    if reported_cost is not None and exposure + 1e-9 < reported_cost:
        raise RuntimeError(
            f"result {run_id!r} budget exposure is below its reported cost"
        )
    if cost_final and reported_cost is None:
        raise RuntimeError(f"result {run_id!r} has an invalid final cost")
    return reported_cost, cost_final, exposure


def render(state_file: Path) -> str:
    state = json.loads(state_file.read_text())
    results = state.get("results", {}) if isinstance(state.get("results"), dict) else {}
    manifest_path = state_file.parent / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        manifest = []
    planned_ids = [
        str(row.get("run_id"))
        for row in manifest
        if isinstance(row, dict) and str(row.get("run_id") or "")
    ] if isinstance(manifest, list) else []
    ordered_ids = planned_ids + sorted(set(results) - set(planned_ids))
    completed = sum(1 for run_id in planned_ids if run_id in results)
    missing = max(0, len(planned_ids) - completed)
    accounting: dict[str, tuple[float | None, bool, float]] = {}
    for run_id, value in results.items():
        if not isinstance(value, dict):
            raise RuntimeError(f"result {run_id!r} is not an object")
        accounting[str(run_id)] = _accounting_view(str(run_id), value)
    total_reported_cost = sum(
        reported_cost or 0.0 for reported_cost, _, _ in accounting.values()
    )
    total_exposure = sum(exposure for _, _, exposure in accounting.values())
    lines = [
        "# Harness benchmark report",
        "",
        (
            f"Planned denominator: {len(planned_ids)}; recorded: {completed}; "
            f"missing: {missing}; reported cost subtotal: ${total_reported_cost:.2f}; "
            f"charged budget exposure: ${total_exposure:.2f}."
        ),
        "",
        "| Run | Status | Score | Pass | Reported cost | Cost final | Budget exposure |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for run_id in ordered_ids:
        value = results.get(run_id)
        if not isinstance(value, dict):
            lines.append(f"| {run_id} | missing | 0.0 | False | n/a | n/a | n/a |")
            continue
        reported_cost, cost_final, exposure = accounting[run_id]
        cost_text = f"${reported_cost:.2f}" if reported_cost is not None else "unknown"
        lines.append(
            f"| {run_id} | {value.get('status')} | {value.get('score', 0):.1f} | "
            f"{value.get('passed', False)} | {cost_text} | "
            f"{'yes' if cost_final else 'no'} | ${exposure:.2f} |"
        )
    return "\n".join(lines) + "\n"

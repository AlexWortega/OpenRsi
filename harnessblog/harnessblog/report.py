from __future__ import annotations

import json
from pathlib import Path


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
    total_cost = sum(float(value.get("usage", {}).get("cost_usd", 0) or 0) for value in results.values())
    lines = [
        "# Harness benchmark report",
        "",
        f"Planned denominator: {len(planned_ids)}; recorded: {completed}; missing: {missing}; cost: ${total_cost:.2f}.",
        "",
        "| Run | Status | Score | Pass | Cost |",
        "|---|---:|---:|---:|---:|",
    ]
    for run_id in ordered_ids:
        value = results.get(run_id)
        if not isinstance(value, dict):
            lines.append(f"| {run_id} | missing | 0.0 | False | $0.00 |")
            continue
        lines.append(f"| {run_id} | {value.get('status')} | {value.get('score', 0):.1f} | {value.get('passed', False)} | ${value.get('usage', {}).get('cost_usd', 0):.2f} |")
    return "\n".join(lines) + "\n"

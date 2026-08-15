from __future__ import annotations

import json
from pathlib import Path

import pytest

from harnessblog.report import render


def _state_file(tmp_path: Path, usage: dict) -> Path:
    run_id = "heat-2d--ouroboros--gpt--r1"
    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps({
            "results": {
                run_id: {
                    "status": "finished",
                    "score": 100.0,
                    "passed": True,
                    "usage": usage,
                }
            }
        }),
        encoding="utf-8",
    )
    (tmp_path / "manifest.json").write_text(
        json.dumps([{"run_id": run_id}]),
        encoding="utf-8",
    )
    return state_file


def test_render_reports_final_cost_and_exposure_separately(tmp_path: Path) -> None:
    report = render(_state_file(tmp_path, {
        "cost_usd": 1.25,
        "cost_final": True,
        "budget_exposure_usd": 1.25,
    }))

    assert "reported cost subtotal: $1.25; charged budget exposure: $1.25." in report
    assert "| heat-2d--ouroboros--gpt--r1 | finished | 100.0 | True | $1.25 | yes | $1.25 |" in report


def test_render_totals_charged_exposure_for_non_final_cost(tmp_path: Path) -> None:
    report = render(_state_file(tmp_path, {
        "cost_usd": 1.25,
        "cost_final": False,
        "budget_exposure_usd": 50.0,
    }))

    assert "reported cost subtotal: $1.25; charged budget exposure: $50.00." in report
    assert "| heat-2d--ouroboros--gpt--r1 | finished | 100.0 | True | $1.25 | no | $50.00 |" in report


def test_render_accepts_legacy_final_cost_without_exposure(tmp_path: Path) -> None:
    report = render(_state_file(tmp_path, {"cost_usd": 2.5, "cost_final": True}))

    assert "reported cost subtotal: $2.50; charged budget exposure: $2.50." in report
    assert "| $2.50 | yes | $2.50 |" in report


def test_render_rejects_non_final_cost_without_exposure(tmp_path: Path) -> None:
    state_file = _state_file(tmp_path, {"cost_usd": 1.25, "cost_final": False})

    with pytest.raises(RuntimeError, match="no authoritative budget_exposure_usd"):
        render(state_file)


def test_render_rejects_malformed_exposure_even_for_final_cost(tmp_path: Path) -> None:
    state_file = _state_file(tmp_path, {
        "cost_usd": 1.25,
        "cost_final": True,
        "budget_exposure_usd": "unknown",
    })

    with pytest.raises(RuntimeError, match="invalid budget_exposure_usd"):
        render(state_file)


def test_render_rejects_exposure_below_reported_cost(tmp_path: Path) -> None:
    state_file = _state_file(tmp_path, {
        "cost_usd": 2.0,
        "cost_final": True,
        "budget_exposure_usd": 1.0,
    })

    with pytest.raises(RuntimeError, match="budget exposure is below its reported cost"):
        render(state_file)

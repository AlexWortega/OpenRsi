import json
import stat
from pathlib import Path

import pytest

from harnessblog.adapters import adapter_for
from harnessblog.models import RunSpec


@pytest.mark.parametrize(
    ("name", "payload", "kind"),
    [
        ("pi", {"type": "assistant_message", "message": {"role": "assistant", "content": "done"}}, "assistant_msg"),
        ("cline", {"type": "say", "say": "text", "text": "done"}, "assistant_msg"),
        ("claude", {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"x": 1}, "id": "t1"}]}}, "tool_use"),
        ("codex", {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}}, "assistant_msg"),
    ],
)
def test_json_adapters(name, payload, kind):
    events = adapter_for(name).parse([json.dumps(payload), "not-json"])
    assert len(events) == 1
    assert events[0].kind == kind


def test_hermes_plain_output():
    events = adapter_for("hermes").parse(["done"])
    assert events[0].kind == "assistant_msg"


def _ouro_spec(model: str) -> RunSpec:
    return RunSpec(
        campaign_id="corrected",
        run_id=f"three-body--ouroboros--{model.rsplit('/', 1)[-1]}--r1",
        task="three-body",
        harness="ouroboros",
        model=model,
        seed=20260812,
        image="harnessblog/ouroboros:6.101.1",
        prompt_hash="abc",
        budget_usd=50.0,
    )


@pytest.mark.parametrize(
    ("model", "provider"),
    [
        ("openai/gpt-5.6-sol", "openai"),
        ("moonshotai/kimi-k3", "moonshotai"),
    ],
)
def test_ouroboros_settings_are_direct_single_model_and_private(
    tmp_path: Path, model: str, provider: str
):
    adapter = adapter_for("ouroboros")
    spec = _ouro_spec(model)
    settings_path = adapter.prepare_run(spec, tmp_path, "sk-or-v1-test-secret")  # type: ignore[attr-defined]
    settings = json.loads(settings_path.read_text(encoding="utf-8"))

    assert settings["OPENROUTER_API_KEY"] == "sk-or-v1-test-secret"
    assert settings["OUROBOROS_REVIEW_MODELS"] == model
    assert settings["OUROBOROS_SCOPE_REVIEW_MODELS"] == model
    assert settings["OUROBOROS_TASK_REVIEW_MODE"] == "auto"
    assert settings["OUROBOROS_REVIEW_ENFORCEMENT"] == "advisory"
    assert settings["OUROBOROS_SAFETY_MODE"] == "off"
    assert settings["OUROBOROS_CONTEXT_MODE"] == "max"
    assert settings["OUROBOROS_RUNTIME_MODE"] == "advanced"
    assert settings["OUROBOROS_MODEL_FALLBACKS"] == model
    assert settings["CLAUDE_CODE_MODEL"] == ""
    assert settings["CLAUDE_AGENT_SDK_MODEL"] == ""
    assert settings["MINIMAX_API_KEY"] == ""
    assert json.loads(settings["OUROBOROS_OR_PROVIDER"]) == {
        "allow_fallbacks": False,
        "only": [provider],
        "require_parameters": True,
    }
    assert settings["OUROBOROS_WEBSEARCH_BACKEND"] == "ddgs"
    slots = json.loads(settings["OUROBOROS_REVIEWER_SLOTS"])
    assert slots == {
        "triad": [{
            "slot_id": "bench_triad_1",
            "route": {"kind": "api_chat", "target_id": model},
            "effort": "high",
        }],
        "scope": [{
            "slot_id": "bench_scope_1",
            "route": {"kind": "api_chat", "target_id": model},
            "effort": "high",
        }],
        "advisory": {"enabled": False, "effort": "low", "kind": "api", "target_id": ""},
    }
    assert settings["OUROBOROS_REVIEW_ROUTES"] == "api_chat"
    assert settings["OUROBOROS_SCOPE_REVIEW_ROUTES"] == "api_chat"
    assert settings["OUROBOROS_REVIEW_SESSION_ROUTE"] == "off"
    assert settings["OUROBOROS_SUBAGENT_HARNESS"] == "off"
    assert settings["OUROBOROS_MAX_SUBAGENT_DEPTH"] == 0
    assert settings["OUROBOROS_EFFORT_TASK"] == "medium"
    assert settings["OUROBOROS_EFFORT_REVIEW"] == "high"
    assert settings["OUROBOROS_EFFORT_SCOPE_REVIEW"] == "high"
    assert settings["TOTAL_BUDGET"] == 50.0
    assert settings["OUROBOROS_PER_TASK_COST_USD"] == 50.0
    assert stat.S_IMODE(settings_path.stat().st_mode) == 0o600

    adapter.scrub_run(tmp_path)  # type: ignore[attr-defined]
    assert json.loads(settings_path.read_text(encoding="utf-8"))["OPENROUTER_API_KEY"] == ""
    assert "sk-or-v1-test-secret" not in settings_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("model", ["openai/gpt-5.6-sol", "moonshotai/kimi-k3"])
def test_ouroboros_command_preserves_native_runtime_and_real_exit(model: str):
    adapter = adapter_for("ouroboros")
    spec = _ouro_spec(model)
    command = adapter.command(spec)[-1]
    assert "openai-compatible" not in command
    assert "OUROBOROS_SETTINGS_PATH=/home/agent/Ouroboros/data/settings.json" in command
    assert "--memory-mode empty" in command
    assert "--timeout 3450" in command
    assert "--disable-tools delegate_start,delegate_wait,delegate_cancel,delegate_answer,claude_code_edit,schedule_subagent,plan_task,switch_model,toggle_evolution,toggle_consciousness,web_search,vlm_query,analyze_screenshot" in command
    assert "--disable-tools advisory_review" not in command
    assert "load_settings" in command
    assert "apply_settings_to_env" in command
    assert "load_reviewer_slot_config" in command
    assert "scope_reviewer_slots" in command
    assert "ouroboros status --json" in command
    assert ".state.supervisor_ready == true" in command
    assert ".state.sha == $sha" not in command
    assert "ready_deadline=$(( $(date +%s) + 120 ))" in command
    assert "timeout --kill-after=1s \"${ready_remaining}s\" ouroboros status" in command
    assert "b5e21697" in command
    assert "b5e216975e8c5653f4b24886e7dcc878399b8124" in command
    assert "OUROBOROS_REVIEW_ROUTES=api_chat" in command
    assert "OUROBOROS_SCOPE_REVIEW_ROUTES=api_chat" in command
    assert "OUROBOROS_REVIEW_SESSION_ROUTE=off" in command
    assert '\"improvement_policy\":\"fixed\"' in command
    assert '\"cost_hard_stop_pct\":0' in command
    assert '\"max_improvement_passes\":1' in command
    assert "--result-json-out /home/agent/ouroboros-task-result.json" in command
    assert 'exit \"$run_rc\"' in command
    assert "exit 0" not in command
    assert "cat /run/prompt.md > /home/agent/ouroboros-prompt.md" in command
    resolved = adapter.resolved_contract(spec)  # type: ignore[attr-defined]
    assert resolved["task_review_mode"] == "auto"
    assert resolved["review_enforcement"] == "advisory"
    assert resolved["provider_routing"] == {
        "allow_fallbacks": False,
        "only": ["openai" if model.startswith("openai/") else "moonshotai"],
        "require_parameters": True,
    }
    assert resolved["websearch_backend"] == "ddgs"
    assert adapter.disabled_tools() == [  # type: ignore[attr-defined]
        "delegate_start",
        "delegate_wait",
        "delegate_cancel",
        "delegate_answer",
        "claude_code_edit",
        "schedule_subagent",
        "plan_task",
        "switch_model",
        "toggle_evolution",
        "toggle_consciousness",
        "web_search",
        "vlm_query",
        "analyze_screenshot",
    ]
    assert resolved["task_acceptance_slots"] == [
        {"model": model, "route": "api_chat", "effort": "high"}
    ]
    assert resolved["topology"] == {
        "max_workers": 10,
        "max_active_subagents_per_root": 6,
        "max_subagent_depth": 0,
        "model_max_concurrency": 3,
        "allow_mutative_subagents": True,
    }


def test_ouroboros_effective_prompt_is_exact_and_not_double_prefixed():
    adapter = adapter_for("ouroboros")
    rendered = adapter.effective_prompt("Build the solver.")  # type: ignore[attr-defined]
    assert rendered.endswith("\n\nBuild the solver.")
    assert rendered.count("Operational requirement:") == 1


def test_malformed_settings_are_overwritten_before_scrub_failure(tmp_path: Path):
    adapter = adapter_for("ouroboros")
    path = adapter.settings_path(tmp_path)  # type: ignore[attr-defined]
    path.parent.mkdir(parents=True)
    path.write_text('{"OPENROUTER_API_KEY":"live-secret"', encoding="utf-8")

    with pytest.raises(RuntimeError, match="were scrubbed"):
        adapter.scrub_run(tmp_path)  # type: ignore[attr-defined]

    assert json.loads(path.read_text(encoding="utf-8")) == {"OPENROUTER_API_KEY": ""}
    assert "live-secret" not in path.read_text(encoding="utf-8")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

from __future__ import annotations

import json
import os
import shlex
from pathlib import Path
from typing import Any

from .base import JsonAdapter
from ..io import atomic_json
from ..models import RunSpec, TraceEvent


class OuroborosAdapter(JsonAdapter):
    name = "ouroboros"

    _OUROBOROS_VERSION = "6.101.1"
    _OUROBOROS_SHA = "b5e216975e8c5653f4b24886e7dcc878399b8124"
    _OUROBOROS_SHORT_SHA = "b5e21697"
    _OUROBOROS_TREE = "0aad326e2b6f1595687b9d13296058acd2aab3a7"
    _OUROBOROS_DESCRIBE = "v6.100.0-35-gb5e21697"
    _OPERATIONAL_REQUIREMENT = (
        "Operational requirement: Treat /workspace itself as the project root. "
        "Do not create a nested project directory. Every deliverable, including "
        "run.sh and output/, must be directly under /workspace."
    )

    _MODEL_KEYS = (
        "OUROBOROS_MODEL",
        "OUROBOROS_MODEL_HEAVY",
        "OUROBOROS_MODEL_LIGHT",
        "OUROBOROS_MODEL_VISION",
        "OUROBOROS_MODEL_CONSCIOUSNESS",
        "OUROBOROS_MODEL_DEEP_SELF_REVIEW",
        "OUROBOROS_WEBSEARCH_MODEL",
    )
    _FORBIDDEN_CREDENTIAL_KEYS = (
        "ANTHROPIC_API_KEY",
        "CLAUDE_AGENT_SDK_MODEL",
        "OPENAI_API_KEY",
        "OPENAI_COMPATIBLE_API_KEY",
        "CLOUDRU_FOUNDATION_MODELS_API_KEY",
        "GIGACHAT_CREDENTIALS",
        "MINIMAX_API_KEY",
    )
    _DISABLED_TOOLS = (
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
    )

    @staticmethod
    def _provider_routing(model: str) -> dict[str, Any]:
        """Pin each benchmark arm to its first-party OpenRouter provider.

        This keeps the requested model unchanged while avoiding endpoint drift
        between third-party implementations.  ``only`` survives Ouroboros'
        same-model transient retry path, so a retry cannot silently leave the
        declared provider cohort.
        """
        providers = {
            "openai/gpt-5.6-sol": "openai",
            "moonshotai/kimi-k3": "moonshotai",
        }
        try:
            provider = providers[model]
        except KeyError as exc:
            raise ValueError(f"no benchmark provider pin is declared for {model!r}") from exc
        return {
            "allow_fallbacks": False,
            "only": [provider],
            "require_parameters": True,
        }

    @staticmethod
    def settings_path(run_dir: Path) -> Path:
        return run_dir / "home" / "Ouroboros" / "data" / "settings.json"

    def effective_prompt(self, prompt: str) -> str:
        """Return the exact text delivered to the benchmark task."""
        return f"{self._OPERATIONAL_REQUIREMENT}\n\n{prompt}"

    def disabled_tools(self) -> list[str]:
        """Return the exact per-task tool restriction carried into Ouroboros."""
        return list(self._DISABLED_TOOLS)

    def resolved_contract(self, spec: RunSpec) -> dict[str, Any]:
        """Non-secret contract that the exact in-container runtime must resolve."""
        model = spec.model
        slot = {"model": model, "route": "api_chat", "effort": "high"}
        return {
            "models": {
                "main": model,
                "heavy": model,
                "light": model,
                "vision": model,
                "consciousness": model,
                "deep_self_review": model,
                "websearch": model,
                "fallbacks": [],
                "review": [model],
                "scope_review": [model],
            },
            "task_acceptance_slots": [slot],
            "scope_slots": [{"slot_id": "bench_scope_1", **slot}],
            "configured_triad": [
                {"slot_id": "bench_triad_1", **slot}
            ],
            "configured_scope": [
                {"slot_id": "bench_scope_1", **slot}
            ],
            "advisory_reviewer_enabled": False,
            "task_review_mode": "auto",
            "review_enforcement": "advisory",
            "context_mode": "max",
            "owner_context_mode": "max",
            "runtime_mode": "advanced",
            "safety_mode": "off",
            "acceptance_max_improvement_passes": 1,
            "budget": {"total_usd": spec.budget_usd, "per_task_usd": spec.budget_usd},
            "efforts": {"task": "medium", "review": "high", "scope_review": "high"},
            "topology": {
                "max_workers": 10,
                "max_active_subagents_per_root": 6,
                "max_subagent_depth": 0,
                "model_max_concurrency": 3,
                "allow_mutative_subagents": True,
            },
            "review_session_route": "off",
            "subagent_harness": "off",
            "provider_routing": self._provider_routing(model),
            "websearch_backend": "ddgs",
            "hosted_credentials_present": [],
            "reviewer_config_source": "structured",
        }

    def _resolved_attestation_script(self, spec: RunSpec) -> str:
        expected = json.dumps(self.resolved_contract(spec), sort_keys=True)
        return f"""
import json
import os
from pathlib import Path

from ouroboros.config import (
    SETTINGS_DEFAULTS,
    apply_settings_to_env,
    get_consciousness_model,
    get_context_mode,
    get_owner_context_mode,
    get_deep_self_review_model,
    get_fallback_models,
    get_heavy_model,
    get_light_model,
    get_max_active_subagents_per_root,
    get_max_subagent_depth,
    get_max_workers,
    get_allow_mutative_subagents,
    get_review_enforcement,
    get_review_models,
    get_runtime_mode,
    get_safety_mode,
    get_scope_review_models,
    get_task_review_mode,
    get_acceptance_max_improvement_passes,
    get_vision_model,
    load_settings,
    resolve_effort,
)
from ouroboros.reviewer_slot_config import load_reviewer_slot_config
from ouroboros.review_substrate import reviewer_slots, scope_reviewer_slots

settings = load_settings()
apply_settings_to_env(settings)
model = str(os.environ.get("OUROBOROS_MODEL") or "")
route_value = lambda value: str(getattr(value, "value", value))
slot_view = lambda row: {{
    "model": str(row.model),
    "route": route_value(row.route),
    "effort": str(row.effort),
}}
configured_view = lambda row: {{
    "slot_id": str(row.slot_id),
    "model": str(row.target_id),
    "route": str(row.kind),
    "effort": str(row.effort),
}}
reviewer_config = load_reviewer_slot_config()
acceptance = reviewer_slots(effort=resolve_effort("review"), role_hint="task acceptance")
scope = scope_reviewer_slots()
hosted_keys = (
    "ANTHROPIC_API_KEY",
    "CLAUDE_AGENT_SDK_MODEL",
    "CLAUDE_CODE_MODEL",
    "OPENAI_API_KEY",
    "OPENAI_COMPATIBLE_API_KEY",
    "CLOUDRU_FOUNDATION_MODELS_API_KEY",
    "GIGACHAT_CREDENTIALS",
    "MINIMAX_API_KEY",
)
resolved = {{
    "models": {{
        "main": model,
        "heavy": get_heavy_model(),
        "light": get_light_model(),
        "vision": get_vision_model(),
        "consciousness": get_consciousness_model(),
        "deep_self_review": get_deep_self_review_model(),
        "websearch": str(os.environ.get("OUROBOROS_WEBSEARCH_MODEL") or ""),
        "fallbacks": get_fallback_models(model),
        "review": get_review_models(),
        "scope_review": get_scope_review_models(),
    }},
    "task_acceptance_slots": [slot_view(row) for row in acceptance],
    "scope_slots": [{{"slot_id": str(row.slot_id), **slot_view(row)}} for row in scope],
    "configured_triad": [configured_view(row) for row in reviewer_config.triad],
    "configured_scope": [configured_view(row) for row in reviewer_config.scope],
    "advisory_reviewer_enabled": bool(reviewer_config.advisory.enabled),
    "task_review_mode": get_task_review_mode(),
    "review_enforcement": get_review_enforcement(),
    "context_mode": get_context_mode(),
    "owner_context_mode": get_owner_context_mode(),
    "runtime_mode": get_runtime_mode(),
    "safety_mode": get_safety_mode(),
    "acceptance_max_improvement_passes": get_acceptance_max_improvement_passes(),
    "budget": {{
        "total_usd": float(os.environ.get("TOTAL_BUDGET") or 0),
        "per_task_usd": float(os.environ.get("OUROBOROS_PER_TASK_COST_USD") or 0),
    }},
    "efforts": {{
        "task": resolve_effort("task"),
        "review": resolve_effort("review"),
        "scope_review": resolve_effort("scope_review"),
    }},
    "topology": {{
        "max_workers": get_max_workers(),
        "max_active_subagents_per_root": get_max_active_subagents_per_root(),
        "max_subagent_depth": get_max_subagent_depth(),
        "model_max_concurrency": int(
            os.environ.get(
                "OUROBOROS_MODEL_MAX_CONCURRENCY",
                SETTINGS_DEFAULTS["OUROBOROS_MODEL_MAX_CONCURRENCY"],
            )
        ),
        "allow_mutative_subagents": get_allow_mutative_subagents(),
    }},
    "review_session_route": str(os.environ.get("OUROBOROS_REVIEW_SESSION_ROUTE") or ""),
    "subagent_harness": str(os.environ.get("OUROBOROS_SUBAGENT_HARNESS") or ""),
    "provider_routing": json.loads(str(os.environ.get("OUROBOROS_OR_PROVIDER") or "{{}}")),
    "websearch_backend": str(os.environ.get("OUROBOROS_WEBSEARCH_BACKEND") or ""),
    "hosted_credentials_present": [key for key in hosted_keys if str(os.environ.get(key) or "").strip()],
    "reviewer_config_source": str(reviewer_config.source),
}}
expected = json.loads({expected!r})
if resolved != expected:
    raise RuntimeError(
        "resolved benchmark configuration mismatch: "
        + json.dumps({{"expected": expected, "resolved": resolved}}, sort_keys=True)
    )
Path("/home/agent/ouroboros-resolved-config.json").write_text(
    json.dumps(resolved, sort_keys=True, indent=2) + "\\n",
    encoding="utf-8",
)
""".strip()

    def settings(self, spec: RunSpec, openrouter_key: str) -> dict[str, Any]:
        """Return the complete benchmark-owned Ouroboros settings delta.

        The direct OpenRouter credential is intentionally persisted only in the
        isolated per-run home.  Every model-bearing slot is pinned to the raw arm
        model so native planning, acceptance review, and native subagents cannot
        silently route to a third API model.
        """
        key = str(openrouter_key or "").strip()
        if not key:
            raise ValueError("a non-empty direct OpenRouter key is required")
        model = spec.model
        provider_routing = self._provider_routing(model)
        reviewer_slots = json.dumps(
            {
                "triad": [
                    {
                        "slot_id": "bench_triad_1",
                        "route": {"kind": "api_chat", "target_id": model},
                        "effort": "high",
                    }
                ],
                "scope": [
                    {
                        "slot_id": "bench_scope_1",
                        "route": {"kind": "api_chat", "target_id": model},
                        "effort": "high",
                    }
                ],
                "advisory": {
                    "enabled": False,
                    "kind": "api",
                    "target_id": "",
                    "effort": "low",
                },
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        settings: dict[str, Any] = {
            "OPENROUTER_API_KEY": key,
            "ANTHROPIC_API_KEY": "",
            "CLAUDE_AGENT_SDK_MODEL": "",
            "OPENAI_API_KEY": "",
            "OPENAI_BASE_URL": "",
            "OPENAI_COMPATIBLE_API_KEY": "",
            "OPENAI_COMPATIBLE_BASE_URL": "",
            "CLOUDRU_FOUNDATION_MODELS_API_KEY": "",
            "GIGACHAT_CREDENTIALS": "",
            "MINIMAX_API_KEY": "",
            "CLAUDE_CODE_MODEL": "",
            "OUROBOROS_MODEL": model,
            "OUROBOROS_MODEL_HEAVY": model,
            "OUROBOROS_MODEL_LIGHT": model,
            "OUROBOROS_MODEL_VISION": model,
            "OUROBOROS_MODEL_CONSCIOUSNESS": model,
            "OUROBOROS_MODEL_DEEP_SELF_REVIEW": model,
            # A stored empty value is replaced by Ouroboros' shipped fallback.
            # Pinning the active model makes get_fallback_models(active) collapse
            # the chain to an actual no-op without admitting a third model.
            "OUROBOROS_MODEL_FALLBACKS": model,
            "OUROBOROS_REVIEW_MODELS": model,
            "OUROBOROS_SCOPE_REVIEW_MODELS": model,
            "OUROBOROS_SCOPE_REVIEW_MODEL": model,
            # This must remain a JSON string.  apply_settings_to_env() stringifies
            # setting values, so persisting a dict would become Python repr and
            # the exact 6.101.1 reviewer-slot parser would reject it.
            "OUROBOROS_REVIEWER_SLOTS": reviewer_slots,
            "OUROBOROS_REVIEW_ROUTES": "api_chat",
            "OUROBOROS_SCOPE_REVIEW_ROUTES": "api_chat",
            "OUROBOROS_REVIEW_SESSION_ROUTE": "off",
            "OUROBOROS_SUBAGENT_HARNESS": "off",
            "OUROBOROS_MAX_SUBAGENT_DEPTH": 0,
            "OUROBOROS_WEBSEARCH_MODEL": model,
            "OUROBOROS_REVIEW_ENFORCEMENT": "advisory",
            "OUROBOROS_TASK_REVIEW_MODE": "auto",
            "OUROBOROS_ACCEPTANCE_MAX_IMPROVEMENT_PASSES": 1,
            "OUROBOROS_EFFORT_TASK": "medium",
            "OUROBOROS_EFFORT_REVIEW": "high",
            "OUROBOROS_EFFORT_SCOPE_REVIEW": "high",
            "OUROBOROS_RUNTIME_MODE": "advanced",
            "OUROBOROS_CONTEXT_MODE": "max",
            "OUROBOROS_CONTEXT_MODE_AUTO_LOW": "false",
            "OUROBOROS_SAFETY_MODE": "off",
            "OUROBOROS_POST_TASK_EVOLUTION": "false",
            "OUROBOROS_POST_TASK_EVOLUTION_CADENCE": "off",
            "OUROBOROS_POST_TASK_EVOLUTION_BUDGET_USD": 0.0,
            "OUROBOROS_EVOLUTION_PERSISTENT_OBJECTIVE": "",
            "OUROBOROS_MAIN_WEB_SEARCH": "off",
            "OUROBOROS_GENERATIVE_PROBE": "0",
            "OUROBOROS_OR_PROVIDER": json.dumps(
                provider_routing,
                sort_keys=True,
                separators=(",", ":"),
            ),
            "OUROBOROS_WEBSEARCH_BACKEND": "ddgs",
            "TOTAL_BUDGET": spec.budget_usd,
            "OUROBOROS_PER_TASK_COST_USD": spec.budget_usd,
        }
        self.assert_model_singleton(settings, spec.model)
        return settings

    def assert_model_singleton(self, settings: dict[str, Any], expected_model: str) -> None:
        model_values = {str(settings.get(key) or "").strip() for key in self._MODEL_KEYS}
        if model_values != {expected_model}:
            raise ValueError(
                f"Ouroboros model slots must be the singleton {expected_model!r}; got {sorted(model_values)!r}"
            )
        for key in ("OUROBOROS_REVIEW_MODELS", "OUROBOROS_SCOPE_REVIEW_MODELS", "OUROBOROS_SCOPE_REVIEW_MODEL"):
            if str(settings.get(key) or "").strip() != expected_model:
                raise ValueError(f"{key} must contain only the arm model")
        if str(settings.get("OUROBOROS_MODEL_FALLBACKS") or "").strip() != expected_model:
            raise ValueError("fallback chain must collapse to the active arm model")
        try:
            provider_routing = json.loads(str(settings.get("OUROBOROS_OR_PROVIDER") or ""))
        except json.JSONDecodeError as exc:
            raise ValueError("OUROBOROS_OR_PROVIDER must be canonical JSON") from exc
        if provider_routing != self._provider_routing(expected_model):
            raise ValueError("OpenRouter provider routing must pin the arm's first-party provider")
        try:
            reviewer_slots = json.loads(str(settings.get("OUROBOROS_REVIEWER_SLOTS") or ""))
        except json.JSONDecodeError as exc:
            raise ValueError("OUROBOROS_REVIEWER_SLOTS must be canonical JSON") from exc
        expected_rows = {
            "triad": ("bench_triad_1", "high"),
            "scope": ("bench_scope_1", "high"),
        }
        for group, (slot_id, effort) in expected_rows.items():
            rows = reviewer_slots.get(group) if isinstance(reviewer_slots, dict) else None
            if not isinstance(rows, list) or len(rows) != 1:
                raise ValueError(f"{group} must contain exactly one reviewer slot")
            row = rows[0]
            route = row.get("route") if isinstance(row, dict) else None
            if (
                not isinstance(row, dict)
                or row.get("slot_id") != slot_id
                or row.get("effort") != effort
                or not isinstance(route, dict)
                or route.get("kind") != "api_chat"
                or route.get("target_id") != expected_model
            ):
                raise ValueError(f"{group} reviewer slot must be the same-arm api_chat route")
        advisory = reviewer_slots.get("advisory") if isinstance(reviewer_slots, dict) else None
        if advisory != {"enabled": False, "effort": "low", "kind": "api", "target_id": ""}:
            raise ValueError("the separate pre-commit advisory reviewer must be disabled")
        if str(settings.get("CLAUDE_CODE_MODEL") or "").strip():
            raise ValueError("Claude Code routing must be disabled")
        if not str(settings.get("OPENROUTER_API_KEY") or "").strip():
            raise ValueError("OPENROUTER_API_KEY must be present")
        if any(str(settings.get(key) or "").strip() for key in self._FORBIDDEN_CREDENTIAL_KEYS):
            raise ValueError("only the direct OpenRouter credential may be configured")

    def prepare_run(self, spec: RunSpec, run_dir: Path, openrouter_key: str) -> Path:
        path = self.settings_path(run_dir)
        if path.exists():
            self.scrub_run(run_dir)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(path.parent, 0o700)
        atomic_json(path, self.settings(spec, openrouter_key))
        os.chmod(path, 0o600)
        persisted = json.loads(path.read_text(encoding="utf-8"))
        self.assert_model_singleton(persisted, spec.model)
        if path.stat().st_mode & 0o077:
            raise PermissionError("isolated Ouroboros settings must not be group/world accessible")
        return path

    def scrub_run(self, run_dir: Path) -> None:
        path = self.settings_path(run_dir)
        if not path.exists():
            return
        try:
            settings = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(settings, dict):
                raise ValueError("settings root is not an object")
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            # A malformed file may still contain a live token. Replace the whole
            # file atomically before surfacing the integrity failure.
            atomic_json(path, {"OPENROUTER_API_KEY": ""})
            os.chmod(path, 0o600)
            raise RuntimeError("malformed isolated settings were scrubbed; refusing to continue") from exc
        settings["OPENROUTER_API_KEY"] = ""
        atomic_json(path, settings)
        os.chmod(path, 0o600)

    def command(self, spec: RunSpec, prompt_path: str = "/run/prompt.md") -> list[str]:
        resolved_script = shlex.quote(self._resolved_attestation_script(spec))
        disabled_tools = shlex.quote(",".join(self.disabled_tools()))
        return ["sh", "-lc", (
            "git init -q /workspace && git -C /workspace config user.email benchmark@local "
            "&& git -C /workspace config user.name benchmark "
            "&& printf '.venv/\\nvenv/\\n__pycache__/\\n*.pyc\\n' > /workspace/.gitignore "
            "&& git -C /workspace add config.json .gitignore "
            "&& git -C /workspace commit -q -m benchmark-baseline "
            f"&& cat {prompt_path} > /home/agent/ouroboros-prompt.md "
            "&& unset OPENROUTER_API_KEY OPENAI_API_KEY OPENAI_BASE_URL "
            "OPENAI_COMPATIBLE_API_KEY OPENAI_COMPATIBLE_BASE_URL ANTHROPIC_API_KEY "
            "ANTHROPIC_AUTH_TOKEN ANTHROPIC_BASE_URL CLAUDE_CODE_MODEL CLAUDE_AGENT_SDK_MODEL "
            "CLOUDRU_FOUNDATION_MODELS_API_KEY GIGACHAT_CREDENTIALS MINIMAX_API_KEY "
            "&& export OUROBOROS_APP_ROOT=/home/agent/Ouroboros "
            "OUROBOROS_REPO_DIR=/opt/ouroboros "
            "OUROBOROS_DATA_DIR=/home/agent/Ouroboros/data "
            "OUROBOROS_SETTINGS_PATH=/home/agent/Ouroboros/data/settings.json "
            "OUROBOROS_REVIEW_ROUTES=api_chat "
            "OUROBOROS_SCOPE_REVIEW_ROUTES=api_chat "
            "OUROBOROS_REVIEW_SESSION_ROUTE=off "
            "OUROBOROS_SUBAGENT_HARNESS=off "
            f"&& python3 -c {resolved_script} "
            f"&& test \"$(git -C /opt/ouroboros rev-parse HEAD)\" = '{self._OUROBOROS_SHA}' "
            f"&& test \"$(git -C /opt/ouroboros rev-parse 'HEAD^{{tree}}')\" = '{self._OUROBOROS_TREE}' "
            f"&& test \"$(git -C /opt/ouroboros describe --tags --always)\" = '{self._OUROBOROS_DESCRIBE}' "
            "&& { cleanup() { kill \"$server_pid\" >/dev/null 2>&1 || true; wait \"$server_pid\" >/dev/null 2>&1 || true; }; "
            "ouroboros server >/home/agent/ouroboros-server.log 2>&1 & server_pid=$!; trap cleanup EXIT; "
            "status_tmp=/home/agent/ouroboros-status.tmp.json; status_file=/home/agent/ouroboros-status.json; "
            "ready_deadline=$(( $(date +%s) + 120 )); "
            "while [ \"$(date +%s)\" -lt \"$ready_deadline\" ]; do "
            "ready_remaining=$(( ready_deadline - $(date +%s) )); "
            "if [ \"$ready_remaining\" -le 0 ]; then break; fi; "
            "if timeout --kill-after=1s \"${ready_remaining}s\" ouroboros status --json >\"$status_tmp\" 2>/dev/null "
            f"&& jq -e --arg version '{self._OUROBOROS_VERSION}' "
            "'.health.version == $version and .state.supervisor_ready == true and ((.state.workers_total | tonumber) > 0)' \"$status_tmp\" >/dev/null; "
            "then mv \"$status_tmp\" \"$status_file\"; break; fi; "
            "if [ \"$(date +%s)\" -lt \"$ready_deadline\" ]; then sleep 1; fi; done; "
            "test -s \"$status_file\" || { cat /home/agent/ouroboros-server.log >&2; kill $server_pid; exit 70; }; "
            f"jq --slurpfile resolved /home/agent/ouroboros-resolved-config.json --arg sha '{self._OUROBOROS_SHA}' "
            f"--arg tree '{self._OUROBOROS_TREE}' --arg describe '{self._OUROBOROS_DESCRIBE}' "
            "'{health:{version:.health.version},state:{sha:.state.sha,branch:.state.branch,supervisor_ready:.state.supervisor_ready,workers_total:.state.workers_total,workers_alive:.state.workers_alive},source:{sha:$sha,tree:$tree,describe:$describe},resolved:$resolved[0]}' "
            "\"$status_file\" > /home/agent/ouroboros-applied-attestation.json; "
            f"ouroboros run --jsonl --timeout 3450 --workspace /workspace "
            f"--memory-mode empty --disable-tools {disabled_tools} "
            "--task-metadata-json '{\"budget_profile\":{\"improvement_policy\":\"fixed\",\"cost_hard_stop_pct\":0,\"max_improvement_passes\":1}}' "
            "--result-json-out /home/agent/ouroboros-task-result.json "
            "--prompt-file /home/agent/ouroboros-prompt.md; run_rc=$?; "
            "if [ \"$run_rc\" -ne 0 ]; then echo '{\"type\":\"status\",\"message\":\"ouroboros exited nonzero\"}' >&2; fi; "
            "exit \"$run_rc\"; }"
        )]

    def convert(self, seq: int, raw: dict[str, Any]) -> TraceEvent | None:
        typ = str(raw.get("type") or raw.get("event") or raw.get("status") or "status")
        text = raw.get("text") or raw.get("message") or raw.get("result") or raw.get("detail")
        tool = raw.get("tool") or raw.get("tool_name")
        if tool:
            kind = "tool_result" if "result" in typ or "complete" in typ else "tool_use"
            return self.event(seq, kind, raw, tool=str(tool), text=str(text or ""), tool_input=raw.get("input") or raw.get("arguments"))
        if "think" in typ or "reason" in typ:
            return self.event(seq, "thinking", raw, text=str(text or ""))
        if text and any(x in typ for x in ("message", "result", "complete", "final", "progress")):
            return self.event(seq, "assistant_msg", raw, text=str(text))
        return self.event(seq, "status", raw, attributes={"event_type": typ})

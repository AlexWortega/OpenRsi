# harnessblog

Experimental CUDA coding-agent harness from OpenRsi. The corrected Ouroboros
cohort in this tree is a new H200 diagnostic cohort; it must not be pooled with
the published RTX A6000 results.

## Corrected Ouroboros cohort

- Two tasks: `three-body` and `heat-2d`.
- Two OpenRouter models: `openai/gpt-5.6-sol` and `moonshotai/kimi-k3`.
- Five preregistered replicates per task/model: 20 scored cells.
- USD 50 per cell, USD 1,000 nominal campaign ceiling.
- The declared H200 cohort may opt into a selected shared GPU; foreign-process
  evidence is retained and timing remains diagnostic.
- One cell is dispatched per invocation so its raw evidence can be inspected
  before another cell starts.
- Ouroboros is built from the exact branch snapshot recorded in the Dockerfile
  and manifest. The image attests its commit, tree, describe string, and version.

Each cell pins main, heavy, light, vision, consciousness, deep-review,
web-search, task-acceptance, triad, scope-review, and native child routes to the
arm model. OpenRouter routing is additionally restricted to the model owner's
first-party provider (`openai` or `moonshotai`), so endpoint retries cannot
silently move the cell onto a third-party implementation. Cross-model fallback,
hosted delegate routes, Claude/Cursor/Claudexor credentials, and model switching
are absent. The task
review mode is `auto`, enforcement is `advisory`, the reviewer panel has one
same-arm `api_chat` slot, context is `max`, runtime is `advanced`, and safety
LLM calls are off. Tools with per-call model overrides (`web_search`,
`vlm_query`, and `analyze_screenshot`) are disabled for these offline tasks;
the inert web-search backend is additionally pinned to pure-retrieval DDGS.
The benchmark is strict single-root: subagent depth is zero,
and both `schedule_subagent` and the optional pre-implementation `plan_task`
tool are disabled. The cross-task worker pool remains 10 and per-model call
concurrency remains 3. Post-delivery task acceptance remains enabled.

The direct OpenRouter credential lives only in the owner-only per-run settings
file while Ouroboros runs. It is scrubbed afterward and exact-key persistence is
scanned fail-closed. The candidate workspace and publication bundle never
receive the credential. Native usage-ledger checks prove Ouroboros' requested
routes; raw-network shell calls remain a disclosed limitation of this
experimental benchmark.

## Evaluation

After the agent exits, the evaluator runs `run.sh` twice with:

- the submitted project mounted read-only;
- two distinct host-owned output directories;
- the authoritative config mounted read-only;
- no network or model credentials;
- CUDA evidence bound to the exact evaluator container and host GPU PID.

The scorer validates fresh regular artifacts, stored FP64 arrays, fixed task
grids, numerical thresholds, two-run determinism, media signatures, and both
CUDA receipts. Agent-reported parity, determinism, ensemble size, or device
names never own a hard gate. Agent exit status and Ouroboros task/review outcome
are retained separately from the independent score.

An OpenRouter request whose usage cannot be authoritatively settled remains
marked non-final. It does not suppress independent evaluation: the campaign
charges the full USD 50 cell cap as conservative exposure and reports exact
cost as unknown. A task-level provider failure is still classified as
infrastructure failure and stops the next dispatch.

## Rootless setup and free canaries

Use only the owner's rootless Docker daemon. Never run these commands against a
shared system daemon.

```bash
export DOCKER_HOST=unix:///run/user/1006/docker.sock
export TMPDIR=/mnt/data/a.razzhigaev/openrsi-tmp
mkdir -p "$TMPDIR"

bash scripts/build-images.sh ouroboros
bash scripts/smoke-images.sh ouroboros
bash scripts/cuda-smoke.sh "$GPU_UUID"
```

Run a dry manifest under a throwaway campaign id. A dry campaign must not be
resumed as a paid campaign because paid manifests bind immutable image digests.

```bash
python3 -m harnessblog.cli run \
  --campaign-id corrected-dry \
  --harness ouroboros \
  --replicates 5 \
  --gpu "$GPU_UUID" \
  --allow-shared-gpu \
  --budget-usd 1000 \
  --reserve-usd 0 \
  --per-run-budget-usd 50 \
  --timeout 3900 \
  --max-new-runs 1 \
  --dry-run
```

## Paid execution

Load the OpenRouter credential without placing it in argv, shell history,
settings committed to git, or a publication artifact. Immediately before the
campaign, verify both key and account remaining credit and run real burst probes
against both exact models.

The internal Ouroboros solve deadline remains 3450 seconds. The 3900-second
outer timeout covers the documented acceptance/finalization and cost-finality
tail; it does not add LLM solve time. Each independent evaluator execution has
its own 900-second bound.

```bash
python3 -m harnessblog.cli run \
  --campaign-id "$CAMPAIGN_ID" \
  --harness ouroboros \
  --replicates 5 \
  --gpu "$GPU_UUID" \
  --allow-shared-gpu \
  --budget-usd 1000 \
  --reserve-usd 0 \
  --per-run-budget-usd 50 \
  --timeout 3900 \
  --max-new-runs 1

# After manually inspecting the previous cell's raw evidence:
python3 -m harnessblog.cli resume "$CAMPAIGN_ID" --max-new-runs 1
```

Campaign state, manifests, reservations, workspaces, task results, runtime
logs, physical usage ledgers, evaluator receipts, and local trace spools live
under `.harnessblog/campaigns/<id>/`. Resume is append-only: an existing run id
is never overwritten or selectively retried.

## Reporting limitations

The tasks and prior results were public before this rerun and network access is
retained, so every root tool trajectory must be audited for benchmark or result
lookup. Timing is diagnostic on the shared H200 host. This is an
experimental personal harness rather than an official leaderboard benchmark;
scores need full config, hardware, evaluator, trace, and denominator disclosure.

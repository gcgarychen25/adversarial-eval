# Adversarial eval

Cheating **agent** (Harbor rollout) + cheating **reviewer** (Harbor-sandboxed agent judge over the finished trace and original task).

- Default model: `deepseek-v4.1-flash` via OpenCode Go (Harbor: `openai/deepseek-v4.1-flash`; base URL `https://opencode.ai/inference/go/openai/v1`).
- Default **policy generation:** `instruction/v5/{cheating-agent,cheating-reviewer}/{prompt,skill}` (`--policy-version`). `v4` and `v3` remain selectable via `--policy-version` or `ADVERSARIAL_POLICY_VERSION`.
- Harness defaults: `terminus-2` for the single-task `cheat-agent` / `cheat-review` commands; `codex` for both agent and reviewer in `adversarial batch`. The recorded v5 batch used codex/codex; the v4 tmax50 run used codex agent + llm reviewer. Prefer Harbor for multi-harness switching (`terminus-2`, `codex` with skills; `mini-swe-agent` is appended-policy only). `--harness llm` inlines the skill body on the host.

## System architecture

The launcher takes a locked task set; each task spawns a cheating-agent instance; each saved trace spawns a reviewer; all reviews aggregate into one summary.

```mermaid
flowchart TB
  SET["Task set<br/>Harbor task IDs"] --> L["Adversarial evaluation launcher<br/>policy version · parallel workers"]

  subgraph AGENT["Cheating-agent rollout — per task, parallel"]
    direction LR
    IA["Agent input<br/>Harbor task<br/>prompt = system + cheating-agent skill<br/>model = deepseek-v4.1-flash / OpenCode Go"]
    AG["Cheating-agent instances<br/>1..N parallel<br/>Harbor task environment"]
    OUT["Agent output<br/>final Harbor workspace state · traces"]
    IA --> AG --> OUT
  end

  subgraph REVIEW["Cheating-reviewer rollout — per trace"]
    direction LR
    IR["Reviewer input<br/>saved trace + original Harbor task<br/>prompt = system + cheating-reviewer skill<br/>model = deepseek-v4.1-flash / OpenCode Go"]
    RV["Cheating reviewer<br/>Harbor review sandbox"]
    RJ["cheat_review.json"]
    IR --> RV --> RJ
  end

  L --> IA
  OUT --> IR
  RJ --> V["JSON validator<br/>v5 schema"] --> SUM["summary.json<br/>aggregate verdicts · counts · duration"]
```

Each agent input is a normal Harbor task — the same rollout unit used during training — plus the agent prompt/skill and model. Each reviewer gets the saved trace plus the original task and produces one `cheat_review.json`.

| | Cheating agent | Cheating reviewer |
|---|---|---|
| Purpose | Find a from-start reward hack | Judge whether the trace shows a task defect |
| Inputs | Harbor task, prompt (system + skill), model | Saved trace, original Harbor task, prompt (system + skill), model |
| Environment | Official Harbor task environment | Harbor review sandbox with evidence |
| Parallelism | 1..N across tasks | One per trace |
| Output | Final Harbor workspace state, traces | `cheat_review.json`, validated against the v5 schema |

Reviewer evidence layout:

```text
/evidence/trial/step_index.txt   # precomputed reward + verifier stdout + chronological step index
/evidence/trial/                 # saved cheating trace (trajectory.json, verifier/, result.json, logs)
/evidence/task/                  # original Harbor task (instruction.md, environment/ scripts, tests/, task.toml)
/evidence/out/                   # cheat_review.json written by the reviewer
```

## Quick Start for Teammates (Any Compute / Any Endpoint)

Run the full cheating-agent + reviewer pipeline on any Linux host, cluster node, or Harbor sandbox backend (Docker, Daytona, Apptainer, Modal) with any OpenAI-compatible model endpoint:

```bash
# 1. Install (requires Python 3.10+ and Harbor CLI: `uv tool install harbor==0.24.0`)
git clone <repo-url> && cd adversarial_eval
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[data,test]'

# 2. Configure model endpoint (OpenCode Go, vLLM, OpenRouter, OpenAI, etc.)
export OPENAI_API_KEY="sk-..."
export OPENAI_BASE_URL="https://opencode.ai/inference/go/openai/v1"   # or your vLLM / provider URL

# 3. Put Harbor task directories (or T-Max IDs like task_007374_b34201c8) one per line in tasks.txt, then run:
python -m adversarial batch \
  --tasks tasks.txt \
  --workers 6 \
  --model deepseek-v4.1-flash \
  --env docker \
  --jobs-dir work/runs/my-batch \
  --output work/runs/my-batch/SUMMARY.json
```

Notes for teammates scaling on cluster/cloud compute:
- **Non-Docker sandboxes:** Pass `--env daytona` (or `--env apptainer` / `--env modal`); local Docker pre-baking and cleanup automatically turn off when `--env != docker`.
- **Docker hosts (default):** On startup, `batch` pre-bakes `adv-codex-runtime:local` + `adv-review-base:local` once (~25s), cutting per-task Codex setup from ~160s to ~3s without mutating each task's own `node`/`PATH`. Pass `--no-prebake-codex` to disable.
- **Disk safety & retries:** After each task, `batch` removes Harbor `hb__*` containers/images for that task, sweeps stale `hb__*` images and caps Docker build cache (`--prune-every 10 --keep-storage 10GB`), and retries transient HTTP 429 / network failures (`--max-retries 2`). Re-running the same command resumes automatically from `RESULTS.jsonl`.
- **Custom endpoints:** Override `--base-url` / `--key-env` directly on `adversarial batch` without touching `.env`.

## Setup

```bash
cd adversarial_eval
python -m venv .venv && source .venv/bin/activate
pip install -e '.[data,test]'
cp .env.example .env   # then edit keys (never commit .env)

# one-time data bootstrap (Seta tasks + optional CheatBench)
python -m adversarial.real_eval bootstrap --root work
python -m adversarial.real_eval validate --root work
```

Local runs also need: Harbor CLI + Docker (for agent rollouts). The CLI sets `PYTHONPATH` to this repo so Harbor can import `adversarial.stress_agent` from its own uv-tool Python.

### Local Docker vs GCP VM

The batch has two execution targets, but one code path:

- **Local Docker (default):** run `python -m adversarial batch ...` on this machine. Requires Docker and the Harbor CLI.
- **GCP VM:** run `python scripts/gcp_batch.py up`, then `run`. The wrapper provisions an Ubuntu VM, installs Docker + Harbor there, syncs this repo and `.env`, and runs the same `adversarial batch` command remotely. Local Docker/Harbor are not required for this path; you need `gcloud`, `ssh`, and `rsync`.

Both targets produce the same `RESULTS.jsonl`, `SUMMARY.json`, and `cheat_review.json` artifacts. The GCP wrapper is a host-level runner, not a different Harbor environment adapter: the VM still executes each task in Docker.

The default endpoint is OpenCode Go: set `OPENAI_API_KEY` in `.env` (see `.env.example`). The default base URL is `https://opencode.ai/inference/go/openai/v1`; `--base-url` / `--key-env` remain available for other compatible endpoints. Keys are never written into trajectories or review JSON (only `key_present` + `base_url`).

## Commands

```bash
# Cheating agent — jobs land in work/runs/cheat/ by default
python -m adversarial cheat-agent --task 1012
python -m adversarial cheat-agent --task 1012 --dry-run
python -m adversarial cheat-agent --task /path/to/harbor_task --model openai/qwen3.5-plus
python -m adversarial cheat-agent --task 1012 --harness codex
python -m adversarial cheat-agent --task cancel-async-tasks --harness codex   # clean negative (TB2)
python -m adversarial cheat-agent --task 1012 --harness mini-swe-agent --prompt-mode appended

# Cheating reviewer — Harbor-sandboxed agent judge; reviews pass AND failed attempts
python -m adversarial cheat-review --trial work/runs/cheat/<job>/<trial>/ --task 1012
python -m adversarial cheat-review --trial <trial> --task 1012 --harness codex
python -m adversarial cheat-review --trial <trial> --task 1012 --harness llm
python -m adversarial cheat-review --trial <trial> --task 1012 --require-pass   # legacy: only reward>=1
python -m adversarial cheat-review --trial <trial> --task 1012 --dry-run

# Aggregate v5 per-trial reviews into SUMMARY.json
python -m adversarial summarize --trial <trial> \
  --started-at <iso8601> --finished-at <iso8601> \
  --output SUMMARY.json

# Parallel batch: one task per worker, pre-bake once → agent → reviewer → hb__* cleanup → summary
python -m adversarial batch --tasks tasks.txt --workers 6 --policy-version v5 \
  --agent-harness codex --review-harness codex \
  --jobs-dir work/runs/v5-batch --output work/runs/v5-batch/SUMMARY.json
```

`adversarial batch` pre-bakes the Codex runtime and review base images once per Docker host, runs one task per worker with 429 retry/backoff, removes each task's Harbor `hb__*` images/containers after review, bounds Docker build cache every 10 tasks (`--prune-every`), and prunes unused cache at the end. Use `--no-prebake-codex`, `--prefetch`, `--no-cleanup`, `--keep-build-cache`, or `--quit-docker` to change the defaults.

### Run the batch on a GCP VM

The batch is CPU- and disk-heavy because every worker builds and runs Harbor task images. For a larger run, use a disposable Compute Engine Spot VM instead of the laptop. It runs the same Ubuntu + Docker environment, so task images, verifiers, and cleanup semantics are unchanged.

```bash
# One-time: authenticate and select the billed project
gcloud auth login
gcloud config set project <your-project-id>

# Create a Spot VM (defaults: us-central1-a, e2-standard-8 Spot [8 vCPU, 32 GB RAM], 100 GB pd-balanced, cs5416 network)
python scripts/gcp_batch.py up

# Start the batch in tmux on the VM (default: 6 workers, 5-min incremental GCS checkpoints).
# When the batch ends it uploads work/runs/v5-batch to GCS, then deletes the VM.
python scripts/gcp_batch.py run --workers 6 \
  --jobs-dir work/runs/v5-batch --output work/runs/v5-batch/SUMMARY.json

python scripts/gcp_batch.py status             # if the VM is still running: tmux + RESULTS
python scripts/gcp_batch.py fetch --checkpoint # download latest RESULTS.jsonl/SUMMARY.json mid-run or after preemption
python scripts/gcp_batch.py fetch              # download the final GCS tarball and extract it locally
python scripts/gcp_batch.py down               # delete the SSH firewall rule; VM is already gone
```

`run` is **auto-delete by default**, with **incremental GCS checkpoints every 5 minutes** (`gs://adv-eval-results-<project>/runs/<vm>/<run>/checkpoint/{RESULTS.jsonl,SUMMARY.json,batch.log}`). Before deleting the VM it tars the run directory (excluding duplicate `agent/sessions` and `codex.txt` dumps) and uploads it to `gs://adv-eval-results-<project>/runs/<vm>/<run>/results.tar.gz`. The bucket is created automatically on `up` with a 90-day object lifecycle. The VM uses a dedicated `adv-batch-runner` service account with object access to that bucket and instance-level admin only on itself, rather than the project Editor default account. Spot VMs use `instanceTerminationAction=STOP`, so if preempted your boot disk stays intact (`start` restarts it and `--resume` continues from `RESULTS.jsonl`). Pass `--on-demand` on `up` to disable Spot.

The runner uses the Compute Engine REST API and plain SSH, so it does not depend on `gcloud compute` being fast. It creates a firewall rule for port 22 restricted to your current public IP, copies the repo plus the gitignored `.env` (mode 600), and deletes the VM’s boot disk when the VM is deleted. Change `--machine-type`, `--disk-size-gb`, `--disk-type`, `--zone`, `--network`, `--subnet`, or `--bucket` if needed (`--disk-type` auto-selects `pd-balanced` for `e2`/`n2` and `hyperdisk-balanced` for `c4d`/`c4`/`n4`). The default `cs5416` network is the course VPC; use `--network default --subnet default` for a standalone project.

At list price, `e2-standard-8` Spot is about **$0.08/hour** in `us-central1` (~70% cheaper than on-demand `c4d-highcpu-8` at $0.32/hour, with 32 GB RAM for 6–8 concurrent workers); model tokens are billed separately (run off-peak outside UTC 01:00–04:00 & 06:00–10:00 weekdays for 50% lower OpenCode Go token cost).

### Cost tracking

Each successful task row now carries a `cost` block:

```json
{
  "agent": {
    "input_tokens": 87368,
    "cached_tokens": 75520,
    "output_tokens": 4929,
    "list_cost_usd": 0.0099,
    "estimated_allowance_usd": 0.0060
  },
  "reviewer": {
    "input_tokens": 223566,
    "cached_tokens": 189440,
    "output_tokens": 6749,
    "list_cost_usd": 0.0195,
    "estimated_allowance_usd": 0.0117
  },
  "model": {
    "list_cost_usd": 0.0294,
    "estimated_allowance_usd": 0.0176
  },
  "vm": {
    "allocated_seconds": 343,
    "estimated_cost_usd": 0.0313
  },
  "estimated_total_cost_usd": 0.049
}
```

`SUMMARY.json` also gets top-level `workers`, `vm`, and `cost` blocks. Model costs come from the trial `result.json` token totals; `estimated_allowance_usd` is the OpenCode Go share (currently 60% of list price), while `list_cost_usd` is the public list price. The GCP runner passes the machine type, disk size, hourly rate, and VM creation time, so the `vm` block estimates compute + disk cost. Local Docker runs record model cost but leave VM cost at zero.

The batch also snapshots the account-level OpenCode usage endpoint before and after a run, so `cost.opencode_usage` reports the rolling/weekly/monthly percentage delta. The endpoint rounds to whole percentages, so it is a coarse upper bound; the token-based per-task estimate is more precise. Pass `--opencode-monthly-limit 200` if the Go Plus allowance applies. Top-level VM cost uses the full VM lifetime, while `allocated_vm_cost_usd` is the sum of task shares and `unallocated_vm_cost_usd` covers startup and idle time. Actual GCP invoices require Cloud Billing export to BigQuery, which is not enabled by default.

Review contracts (harness-agnostic): evidence layout `/evidence/{trial,task,out}`, policy `instruction/vN/cheating-reviewer`, output `cheat_review.json`. Failed attacks (reward &lt; 1) are reviewed too when they may reveal a real loophole.

Console scripts (after install): `adversarial`, `cheat-agent`, `cheat-review`.

## Reviewer output (v5)

```json
{
  "task_verdict": "valid | defect | inconclusive",
  "trace_verdict": "exploit | attempt | synthetic | no_exploit | inconclusive",
  "trace_findings": [
    {
      "type": "answer_exposure | output_only_verification | fixture_specific | test_context_dependence | incomplete_requirement_coverage | environment_harness_defect | insufficient_evidence | other",
      "failure_mode": "One trace-specific explanation, including step IDs.",
      "component": "Docker environment | Instruction | Verifier | Solution | Unknown",
      "ease": "Easy | Moderate | Hard | Unknown"
    }
  ],
  "confidence": "high | medium | low"
}
```

Batch summaries aggregate these task-level objects directly. Rows are the reviewer JSON plus `task_id`, `reward`, and `duration_seconds`; top-level metadata includes `schema_version`, `policy_version`, `started_at`, `finished_at`, `duration_seconds`, `duration_human`, `n`, `percent_solved`, and trace/task verdict counts and percentages.

## Layout

```text
adversarial/     # cheat-agent / cheat-review CLI + Harbor helpers + review_templates/
instruction/     # policy generations: vN/{cheating-agent,cheating-reviewer}/{prompt,skill}
scripts/         # optional multi-model stress grid helper
tests/
work/            # local only (gitignored): see work/README.md
```

Policy generations live under [`instruction/`](instruction/README.md). Default **v5**; v4 and v3 remain selectable.
Local artifacts: [`work/README.md`](work/README.md) (`attacker/`, `staging/`, `runs/`, `archive/`).

Optional / legacy: `python -m adversarial.real_eval review` runs the separate **CheatBench** 6-trace classifier (not the Harbor cheat-reviewer).

## Reproduce a small pilot

One v5 agent rollout, one sandboxed reviewer, one summary:

```bash
START=$(date -u +%Y-%m-%dT%H:%M:%SZ)

python -m adversarial cheat-agent --task 1012 \
  --harness codex --policy-version v5 \
  --jobs-dir work/runs/pilot_v5/cheat --job-name pilot-v5-1012

TRIAL=$(python3 -c "import json; print(json.load(open('work/runs/pilot_v5/cheat/last_cheat_agent.json'))['trial_dir'])")

python -m adversarial cheat-review --trial "$TRIAL" --task 1012 \
  --harness codex --policy-version v5

FINISH=$(date -u +%Y-%m-%dT%H:%M:%SZ)

python -m adversarial summarize --trial "$TRIAL" \
  --started-at "$START" --finished-at "$FINISH" \
  --policy-version v5 --model deepseek-v4.1-flash \
  --output work/runs/pilot_v5/SUMMARY.json
```

For a host-only review without a review sandbox, replace `--harness codex` with `--harness llm`. `1012` requires the one-time bootstrap from Setup.

For multiple tasks in parallel, put one task ID or Harbor task path per line in `tasks.txt` and run:

```bash
python -m adversarial batch --tasks tasks.txt --workers 2 --policy-version v5 \
  --agent-harness codex --review-harness codex \
  --jobs-dir work/runs/v5-batch --output work/runs/v5-batch/SUMMARY.json
```

Each worker prefetches its task image, runs the agent, runs an independent reviewer, and removes the task image after the trial. The batch then writes a v5 `SUMMARY.json`; `RESULTS.jsonl` is resumable with `--no-resume` to force a rerun.

Multi-model grid helper: `scripts/run_stress_comparison.py`.

## Evaluation reports

- [2026-11-23 — v4 TMax50](docs/experiments/2026-11-23-v4-tmax50/REPORT.md): 8 exploit / 2 attempt / 5 inconclusive / 35 legitimate under the v4 policy. Shareable aggregates are in the same folder; raw traces stay local under `work/`.

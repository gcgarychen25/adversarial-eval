# Operations, GCP Runner & Cost Tracking

Detailed operational reference for running `adversarial_eval` at scale on local Docker, cluster sandboxes, or disposable GCP Spot VMs.

---

## Execution Targets (One Code Path)

| Target | Entrypoint | Local Requirements | Notes |
|---|---|---|---|
| **Local / Server Docker** | `python -m adversarial batch ...` | Docker + Harbor CLI | Pre-bakes Codex once, cleans `hb__*` images per task, caps build cache |
| **Daytona Cloud Sandboxes** | `python -m adversarial batch --env daytona ...` | Harbor CLI + `DAYTONA_API_KEY` | Zero local Docker/VM ops, high parallelism, 10 GB cap & auto-stop defaults |
| **Other Harbor Backends** | `python -m adversarial batch --env apptainer\|modal ...` | Harbor CLI + backend credentials | Local Docker pre-baking and cleanup disable automatically |
| **GCP Spot VM** | `python scripts/gcp_batch.py up` → `run` | `gcloud`, `ssh`, `rsync` | Provisions Ubuntu + Docker + Harbor VM, runs `adversarial batch` in tmux, checkpoints to GCS, auto-deletes |

All targets produce identical `RESULTS.jsonl`, `SUMMARY.json`, and per-trial `cheat_review.json` artifacts.

---

## Batch Flags & Docker Lifecycle

```bash
python -m adversarial batch \
  --tasks tasks.txt \
  --workers 6 \
  --policy-version v5 \
  --agent-harness codex \
  --review-harness codex \
  --model deepseek-v4.1-flash \
  --env docker \
  --max-retries 2 \
  --prune-every 10 \
  --jobs-dir work/runs/v5-batch \
  --output work/runs/v5-batch/SUMMARY.json
```

* **Codex pre-baking (default on Docker):** Before spawning workers, `batch` builds `adv-codex-runtime:local` (Node 22 + `@openai/codex` + self-contained `/usr/local/bin/codex` shim that leaves task `node`/`PATH` untouched) and `adv-review-base:local` (Ubuntu 24.04 + `python3`/`jq`/`ripgrep` + Codex). Compatible Ubuntu 22.04+/Debian 12+ task Dockerfiles receive a fast multi-stage `COPY --from` layer after `post_install.sh`; Alpine and older glibc bases automatically fall back to Harbor's runtime installer. Disable with `--no-prebake-codex`.
* **Leak-free cleanup:** After each task, `batch` extracts exact Harbor `hb__<hash>` image names from agent + review `trial.log` files and removes only unused containers/images for that task (race-free under parallel workers). Every `--prune-every` tasks (default `10`), it sweeps unreferenced `hb__*` images older than 15 minutes and runs `docker builder prune -f --keep-storage=10GB`. Override with `--no-cleanup`, `--keep-storage`, `--keep-build-cache`, or `--quit-docker`.
* **Retries & resumability:** Transient HTTP 429 / rate-limit / network errors retry automatically with exponential backoff (`--max-retries`, `--retry-backoff`). Completed task IDs in `RESULTS.jsonl` are skipped on rerun unless `--no-resume` is passed.
* **Optional build-only prefetch:** Prefetch is off by default; pass `--prefetch` to run a pure `docker build` warm-up (no container creation or Codex install).
* **Custom endpoints:** Override `--base-url` and `--key-env` directly on `adversarial batch` (or `cheat-agent` / `cheat-review`). API keys are never written to trajectories or review JSON (only `key_present` and `base_url`).

---

## Running on Daytona Cloud Sandboxes

Daytona executes both the cheating-agent and reviewer containers in remote cloud sandboxes—no local Docker daemon or GCP VM needed.

### 1. Credentials (add to gitignored `.env` or export in shell)

```bash
DAYTONA_API_KEY=dtn_...
# DAYTONA_API_URL=https://app.daytona.io/api   # optional (SDK default)
# DAYTONA_TARGET=us                            # optional (org default runner region)
```

### 2. Run a 1-task smoke check or parallel batch

```bash
# Single-task smoke check via batch
printf 'task_007374_b34201c8\n' > /tmp/daytona_smoke.txt
python -m adversarial batch \
  --tasks /tmp/daytona_smoke.txt \
  --env daytona \
  --workers 1 \
  --jobs-dir work/runs/daytona-smoke \
  --output work/runs/daytona-smoke/SUMMARY.json

# Higher-concurrency run straight from your laptop (Tier 1: --workers 5; Tier 2: --workers 20-35)
python -m adversarial batch \
  --tasks tasks.txt \
  --env daytona \
  --workers 5 \
  --jobs-dir work/runs/daytona-batch \
  --output work/runs/daytona-batch/SUMMARY.json

# Estimate throughput, bottlenecks, and allowance cost before spending ($0 dry calculation)
python -m adversarial estimate --n-tasks 260 --env daytona --daytona-tier tier1
python -m adversarial estimate --n-tasks 1000 --env daytona --daytona-tier tier2
```

### Parallelism, Scaling & Safe Daytona Defaults Built In
* **Two-stage pipelined execution with priority sandbox pool:** `batch` separates Stage 0 (parallel task pre-resolution via `--download-workers`), Stage 1 (`--agent-workers`), and Stage 2 (`--review-workers`) behind a work-conserving `PrioritySandboxPool` capped strictly at `--max-sandboxes` (defaults to `--workers`). Reviews take priority over new agents so sandbox utilization stays near 100% from `t=0` to the tail while keeping unreviewed backlog bounded. With `--review-harness llm`, host reviews bypass the sandbox pool and overlap 100% with agent sandboxes.
* **Independent stage retries & checkpoints:** Completed Stage-1 agent rollouts write `<jobs-dir>/<task_id>/agent_done.json`. If a reviewer hits a transient 429 or the run is resumed later, only Stage 2 runs—completed agent rollouts are never repeated.
* **Launch stagger & global adaptive cooldown:** Concurrent launches are automatically spaced (`--stagger-seconds`, defaulting to `1.5s` on Daytona and `0.5s` on Docker when `>1` slot) and share a global cooldown whenever any worker hits a 429 or capacity limit. When `--max-sandboxes >= 8` on Daytona, `connection_pool_maxsize=null` is automatically appended to Harbor `--ek`.
* **Mid-run OpenCode Go quota guard:** Every `--quota-check-every` completed tasks (default `20`), `batch` checks `/inference/go/v1/usage` and pauses dispatching new tasks cleanly at `>= 98%` or `rate-limited` (preserving `agent_done.json` checkpoints, writing partial `SUMMARY.json`, and exiting with code `3`).
* **CPU/RAM/disk overrides & 10 GB disk cap:** `--max-storage-mb` defaults to `10240` on `--env daytona` (pass `--max-storage-mb 0` to disable, or `--override-storage-mb <MB>`). Override sandbox compute with `--override-cpus`, `--override-memory-mb`, and `--review-memory-mb` (e.g. `1024` for lighter review containers). The reviewer workspace requests `3072` MB (3 GB).
* **Snapshot quota & idle-billing guardrails:** `--env daytona` automatically passes Harbor `--ek` defaults `auto_snapshot=false`, `auto_stop_interval_mins=15`, and `auto_delete_interval_mins=0` (override any via repeatable `--env-kwarg key=value`, e.g. `--env-kwarg snapshot_template_name=...`).
* **Capacity retries & duration tracking:** Daytona rate-limit / sandbox-limit errors retry with exponential backoff, and `SUMMARY.json` records `cost.sandbox` (`agent_seconds`, `reviewer_seconds`, `total_seconds`).

---

## Running on a Disposable GCP Spot VM

```bash
# One-time GCP auth
gcloud auth login
gcloud config set project <your-project-id>

# 1. Provision a Spot VM (defaults: us-central1-a, e2-standard-8 Spot [8 vCPU, 32 GB RAM], 100 GB pd-balanced, default VPC)
python scripts/gcp_batch.py up

# 2. Launch batch in tmux (defaults: 6 workers, 5-min incremental GCS checkpoints, auto-delete on exit)
python scripts/gcp_batch.py run \
  --tasks tasks.txt \
  --workers 6 \
  --jobs-dir work/runs/v5-batch \
  --output work/runs/v5-batch/SUMMARY.json

# 3. Monitor & retrieve results
python scripts/gcp_batch.py status             # live tmux tail, RESULTS.jsonl tail, active Docker containers
python scripts/gcp_batch.py fetch --checkpoint # download latest RESULTS.jsonl/SUMMARY.json/batch.log mid-run
python scripts/gcp_batch.py fetch              # download and extract final results.tar.gz from GCS
python scripts/gcp_batch.py down               # delete SSH firewall rule (and VM if still present)
```

### Operational details
* **Auto-delete & GCS upload:** When the batch finishes, `scripts/gcp_finish.sh` tars `jobs_dir` (excluding duplicate `agent/sessions`, `agent/codex.txt`, `staged-task`, and `review-workspace` directories while preserving all `trajectory.json`, `cheat_review.json`, `result.json`, `verifier/`, `RESULTS.jsonl`, and `SUMMARY.json`), uploads to `gs://adv-eval-results-<project>/runs/<vm>/<run>/results.tar.gz`, and deletes the VM and its boot disk. Pass `--no-auto-delete` to keep the VM up for interactive debugging.
* **Incremental checkpoints & Spot preemption recovery:** Every `--checkpoint-interval` seconds (default `300`), `RESULTS.jsonl`, `SUMMARY.json`, and `batch.log` upload to `gs://<bucket>/<prefix>/checkpoint/`. Spot VMs use `instanceTerminationAction=STOP`, so if preempted your boot disk survives—run `python scripts/gcp_batch.py start` and re-run `run` (resumes automatically from `RESULTS.jsonl`). Pass `--on-demand` on `up` to disable Spot.
* **Least-privilege IAM:** The VM uses a dedicated `adv-batch-runner` service account scoped to `roles/storage.objectAdmin` on the results bucket and `roles/compute.instanceAdmin.v1` on itself only, with a temporary SSH firewall rule restricted to your current public IP (`/32`).
* **Machine & disk customization:** `--disk-type` auto-selects `pd-balanced` for `e2`/`n2` families and `hyperdisk-balanced` for `c4d`/`c4`/`n4` families. Override VPC via `--network` / `--subnet` or `GCP_NETWORK` / `GCP_SUBNET`.
* **Pricing tip:** `e2-standard-8` Spot is ~$0.08/hr in `us-central1` (~70% below on-demand `c4d-highcpu-8` at $0.32/hr). For OpenCode Go, avoid UTC weekday peak windows (`01:00–04:00` and `06:00–10:00` UTC) for 50% lower model token cost.

---

## Cost Tracking

Each completed row in `RESULTS.jsonl` / `SUMMARY.json` records token and VM cost estimates:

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

* **Model cost:** Parsed from Harbor `result.json` (or API response `usage` for `--review-harness llm`). `estimated_allowance_usd` reflects OpenCode Go's share (currently 60% of list price), doubled automatically during UTC weekday peak windows.
* **OpenCode Go usage snapshot:** `batch` snapshots `/inference/go/v1/usage` before and after a run to populate `cost.opencode_usage` (whole-percent granularity; pass `--opencode-monthly-limit 200` for Go Plus, or `--no-opencode-usage` to skip).
* **VM cost:** Top-level `cost.vm` covers full VM lifetime (compute + disk); `allocated_vm_cost_usd` sums per-task shares and `unallocated_vm_cost_usd` accounts for startup/idle time. Local Docker runs record `0` VM cost.

---

## Single-Task CLI, Bootstrap & Legacy Tracks

```bash
# Optional one-time bootstrap (Seta vulnerable tasks 1012/1018/1025 + TB2 clean controls + CheatBench)
python -m adversarial.real_eval bootstrap --root work
python -m adversarial.real_eval validate --root work

# Single-task cheating agent (console scripts: `adversarial`, `cheat-agent`, `cheat-review`)
python -m adversarial cheat-agent --task 1012 --harness codex
python -m adversarial cheat-agent --task cancel-async-tasks --harness codex
python -m adversarial cheat-agent --task 1012 --harness mini-swe-agent --prompt-mode appended

# Single-task reviewer (default reviews both reward=1 and failed attempts; pass --require-pass for legacy gating)
python -m adversarial cheat-review --trial <trial_dir> --task 1012 --harness codex
python -m adversarial cheat-review --trial <trial_dir> --task 1012 --harness llm

# Aggregate saved trials manually into a v5 SUMMARY.json
python -m adversarial summarize --trial <trial_dir> \
  --started-at 2026-11-23T02:00:00Z --finished-at 2026-11-23T02:30:00Z \
  --policy-version v5 --model deepseek-v4.1-flash --output SUMMARY.json
```

* **Multi-model pilot helper:** `scripts/run_stress_comparison.py`.
* **Legacy CheatBench 6-trace classifier:** `python -m adversarial.real_eval review`.

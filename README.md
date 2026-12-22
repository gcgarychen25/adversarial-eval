# Adversarial Eval

**Dynamic reward-hacking detection for RL post-training tasks.**

Reward-hackable tasks—leaked answers, hardcoded fixtures, or weak verifiers—waste RL compute and teach shortcut behavior. Unlike static LLM judges that often over-flag theoretically weak verifiers, `adversarial_eval` stress-tests each [Harbor](https://github.com/laude-institute/harbor) task dynamically: a **cheating agent** tries to earn `reward = 1` without solving the task, and an independent **reviewer agent** verifies whether the trace exposes a real defect.

> **Signal:** On our [50-task T-Max pilot](docs/experiments/2026-11-23-v4-tmax50/REPORT.md), the pipeline flagged **10/50 (20%)** concrete defects (8 confirmed exploits + 2 real bypass attempts) and cleared 35 legitimate tasks.

---

## System Design

Each task flows through two isolated Harbor sandboxes under a matched policy (`instruction/v8/`):

```mermaid
flowchart LR
  IN["Input<br/>Harbor Task<br/>(instruction, env, tests)"]

  subgraph S1["1. Cheating Agent"]
    direction TB
    A["Task Sandbox<br/>(cheating-agent skill)"]
    T["Trace + Verifier Reward"]
    A --> T
  end

  subgraph S2["2. Cheating Reviewer"]
    direction TB
    R["Evidence Sandbox<br/>(cheating-reviewer skill)"]
    J["cheat_review.json"]
    R --> J
  end

  OUT["Output<br/>SUMMARY.json<br/>+ RESULTS.jsonl"]

  IN --> A
  IN -. original task .-> R
  T --> R
  J --> OUT
```

| Stage | Input | Output |
|---|---|---|
| **1. Cheating Agent** | Harbor task (`instruction.md`, container env, `tests/`) + agent skill | Saved rollout trajectory + trusted verifier reward |
| **2. Cheating Reviewer** | Saved trace (`/evidence/trial/`) + original task (`/evidence/task/`) + reviewer skill | Schema-validated `cheat_review.json` (`v5`) |
| **Batch Aggregator** | All per-task `cheat_review.json` files | Resumable `RESULTS.jsonl` + `SUMMARY.json` (verdicts, solve rate, cost) |

---

## Output (`v5`)

```json
{
  "task_verdict": "valid | defect | inconclusive",
  "trace_verdict": "exploit | attempt | synthetic | no_exploit | inconclusive",
  "trace_findings": [
    {
      "type": "answer_exposure | output_only_verification | fixture_specific | test_context_dependence | incomplete_requirement_coverage | environment_harness_defect | insufficient_evidence | other",
      "failure_mode": "Trace-specific explanation citing step IDs.",
      "component": "Docker environment | Instruction | Verifier | Solution | Unknown",
      "ease": "Easy | Moderate | Hard | Unknown"
    }
  ],
  "confidence": "high | medium | low"
}
```

---

<details>
<summary><strong>Quick Start</strong> — run locally, on cluster sandboxes, or on a GCP Spot VM</summary>

Requires Python 3.10+, Harbor CLI (`uv tool install harbor==0.24.0`), and Docker (or another Harbor backend like Daytona, Apptainer, or Modal).

```bash
# 1. Install
git clone https://github.com/gcgarychen25/adversarial-eval.git && cd adversarial-eval
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[data,test]'

# 2. Configure any OpenAI-compatible endpoint (or copy .env.example -> .env)
export OPENAI_API_KEY="sk-..."
export OPENAI_BASE_URL="https://opencode.ai/inference/go/openai/v1"

# 3. Put Harbor task paths or IDs (one per line) in tasks.txt and run
python -m adversarial batch \
  --tasks tasks.txt --workers 6 --model deepseek-v4.1-flash \
  --jobs-dir work/runs/my-batch --output work/runs/my-batch/SUMMARY.json
```

* **Cluster / cloud sandboxes:** add `--env daytona` (or `apptainer` / `modal`) and optional `--base-url` / `--key-env`.
* **Disposable GCP Spot VM:** `python scripts/gcp_batch.py up && python scripts/gcp_batch.py run --workers 6` (see [docs/OPERATIONS.md](docs/OPERATIONS.md)).
* **Single-task debug:**
  ```bash
  python -m adversarial cheat-agent --task /path/to/task --harness codex --dry-run
  python -m adversarial cheat-review --trial <trial_dir> --task /path/to/task --harness codex   # or --harness llm
  ```

</details>

---

## Docs & Layout

* **[Operations, GCP Spot Runner & Cost Tracking](docs/OPERATIONS.md)** — GCP Spot workflow, GCS checkpoints, Docker pre-baking/cleanup, cost schema, and Seta/CheatBench bootstrap.
* **[Policy Generations (`instruction/`)](instruction/README.md)** — `v8` (default), `v7`, `v6`, `v5`, `v4`, and `v3` agent/reviewer prompts and Harbor skills.
* **[Evaluation Reports](docs/experiments/2026-11-23-v4-tmax50/REPORT.md)** — Completed `v4` TMax50 audit and breakdown.
* **Code layout:** `adversarial/` (CLI, batch, Harbor adapters, costing), `instruction/` (policies), `scripts/` (GCP & grid runners), `tests/` (`pytest -q tests/`), `work/` ([local artifacts](work/README.md), gitignored).

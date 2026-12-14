"""Two-stage pipelined parallel task runner: pre-resolve -> agent pool -> review pool."""
from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

from .costing import (
    fetch_opencode_usage,
    is_peak,
    model_cost,
    opencode_rate_limit_reason,
    read_report_usage,
    read_trial_duration_seconds,
    read_usage,
    usage_delta,
    vm_cost,
)
from .docker_opt import (
    CODEX_RUNTIME_IMAGE,
    REVIEW_BASE_IMAGE,
    cleanup_task_docker,
    ensure_codex_runtime_image,
    ensure_review_base_image,
    extract_harbor_images,
    prune_build_cache,
)
from .env import (
    apply_cursor_env,
    apply_daytona_env,
    apply_devin_env,
    apply_grok_env,
    apply_openai_compat,
    redact_cursor_config,
    redact_daytona_config,
    redact_devin_config,
    redact_grok_config,
    sweep_stale_daytona_sandboxes,
)
from .harness import read_reward
from .reporting import build_summary, write_summary
from .review_harness import load_and_parse_review
from .reviewer import canonical_task_id
from .throughput import PrioritySandboxPool, RateLimitGate

_RESULTS_LOCK = threading.Lock()
_PRUNE_LOCK = threading.Lock()
_DOWNLOAD_LOCKS_GUARD = threading.Lock()
_DOWNLOAD_LOCKS: dict[str, threading.Lock] = {}

_RATE_LIMIT_MARKERS = (
    '429',
    'rate limit',
    'rate_limit',
    'too many requests',
    'too many sandboxes',
    'sandbox limit',
    'limit exceeded',
    'daytonaratelimiterror',
    'capacity',
    'quota',
    'overloaded',
)
_TRANSIENT_MARKERS = (
    *_RATE_LIMIT_MARKERS,
    '502',
    '503',
    '504',
    'bad gateway',
    'service unavailable',
    'gateway timeout',
    'connection reset',
    'connection aborted',
    'cannot connect',
    'timed out',
    'timeoutexpired',
    'temporary failure',
    'incomplete chunked read',
    'unexpected eof',
    'remote end closed connection',
    'daytonaerror',
    'failed to get session command',
    'environmentstarttimeout',
    'unable to fetch some archives',
    '404  not found',
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace('+00:00', 'Z')


def _parse_dt(value: str | None, default: datetime) -> datetime:
    if not value:
        return default
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return default
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _harbor_model(model: str) -> str:
    return model if '/' in model else f'openai/{model}'


def _read_tasks(path: Path) -> list[str]:
    items = []
    for line in path.read_text().splitlines():
        line = line.split('#', 1)[0].strip()
        if line:
            items.append(line)
    return items


def _run(args: list[str], *, cwd: Path, env: dict, timeout: int, log_path: Path) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        args, cwd=cwd, env=env, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
    )
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(
        f'$ {" ".join(args)}\n\n--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}\n'
    )
    return proc


def _download_lock_for(raw: str) -> threading.Lock:
    with _DOWNLOAD_LOCKS_GUARD:
        lock = _DOWNLOAD_LOCKS.get(raw)
        if lock is None:
            lock = threading.Lock()
            _DOWNLOAD_LOCKS[raw] = lock
        return lock


def _resolve_task(raw: str, root: Path, cwd: Path) -> Path:
    candidate = Path(raw).expanduser()
    if candidate.is_dir() and (candidate / 'task.toml').is_file():
        return candidate.resolve()

    local = root / 'attacker' / 'tmax' / 'tasks' / raw
    if (local / 'task.toml').is_file():
        return local.resolve()
    if (local / 'task' / 'task.toml').is_file():
        return (local / 'task').resolve()

    cases_path = root / 'attacker' / 'cases.json'
    if cases_path.is_file():
        cases = json.loads(cases_path.read_text())
        for case in cases:
            if case.get('task_id') == raw:
                path = Path(case['task_path'])
                if path.is_dir() and (path / 'task.toml').is_file():
                    return path.resolve()

    if raw.startswith('task_'):
        with _download_lock_for(raw):
            # Re-check after acquiring per-task lock in case another worker downloaded it.
            if (local / 'task.toml').is_file():
                return local.resolve()
            if (local / 'task' / 'task.toml').is_file():
                return (local / 'task').resolve()
            target = root / 'attacker' / 'tmax' / 'tasks'
            target.mkdir(parents=True, exist_ok=True)
            cmd = ['harbor', 'download', f'tmax/{raw}', '-o', str(target), '--overwrite']
            proc = subprocess.run(cmd, cwd=cwd, text=True, capture_output=True)
            if proc.returncode == 0:
                if (target / raw / 'task.toml').is_file():
                    return (target / raw).resolve()
                if (target / raw / 'task' / 'task.toml').is_file():
                    return (target / raw / 'task').resolve()

    raise FileNotFoundError(f'Cannot resolve task {raw!r}; pass a Harbor task directory')


def _task_id(task: Path) -> str:
    return canonical_task_id(task)


def _cleanup_task_images(task_id: str, *, image_names: set[str] | None = None,
                         sweep_stale_hb_minutes: int | None = None) -> dict[str, int]:
    return cleanup_task_docker(
        task_id,
        image_names=image_names,
        sweep_stale_hb_minutes=sweep_stale_hb_minutes,
    )


def _prefetch(task: Path, task_id: str, *, worker_dir: Path, env_name: str,
              env: dict, timeout: int) -> None:
    """Optional build-only image warm-up (no container creation, no Codex install)."""
    if env_name != 'docker':
        return
    env_dir = task / 'environment'
    dockerfile = env_dir / 'Dockerfile'
    if not dockerfile.is_file():
        return
    cmd = ['docker', 'build', '-f', str(dockerfile), str(env_dir)]
    proc = _run(cmd, cwd=task.parent, env=env, timeout=timeout,
                log_path=worker_dir / 'prefetch.log')
    if proc.returncode != 0:
        raise RuntimeError(f'prefetch docker build failed for {task_id}; see {worker_dir / "prefetch.log"}')


def _is_retryable_failure(exc: Exception, log_paths: list[Path]) -> tuple[bool, bool]:
    """Classify whether a failed attempt is transient (and whether it hit rate limits)."""
    chunks = [str(exc)]
    for path in log_paths:
        if path.is_file():
            try:
                text = path.read_text(encoding='utf-8', errors='replace')
                chunks.append(text[-6000:])
            except OSError:
                continue
    combined = '\n'.join(chunks).lower()
    rate_limited = any(marker in combined for marker in _RATE_LIMIT_MARKERS)
    if rate_limited:
        return True, True
    if isinstance(exc, subprocess.TimeoutExpired):
        return True, False
    retryable = any(marker in combined for marker in _TRANSIENT_MARKERS)
    return retryable, False


def _agent(task: Path, task_id: str, *, worker_dir: Path, jobs_dir: Path, policy_version: str,
           model: str, agent_harness: str, env_name: str, prebake_codex: bool,
           env_kwargs_raw: list[str] | None, override_cpus: int | None,
           override_memory_mb: int | None, override_storage_mb: int | None,
           max_storage_mb: int | None,
           base_url: str | None, key_env: str, timeout: int, env: dict, cwd: Path) -> dict:
    job_name = f'batch-{task_id}-{int(time.time())}'
    args = [
        sys.executable, '-m', 'adversarial', 'cheat-agent',
        '--task', str(task),
        '--model', model,
        '--harness', agent_harness,
        '--prompt-mode', 'system',
        '--policy-version', policy_version,
        '--env', env_name,
        '--jobs-dir', str(jobs_dir),
        '--job-name', job_name,
        '--stage-dir', str(worker_dir / 'staged-task'),
        '--skill-stage-dir', str(worker_dir / 'agent-skill'),
        '--key-env', key_env,
        '--timeout', str(timeout),
    ]
    for item in env_kwargs_raw or []:
        args.extend(['--env-kwarg', item])
    if override_cpus is not None:
        args.extend(['--override-cpus', str(override_cpus)])
    if override_memory_mb is not None:
        args.extend(['--override-memory-mb', str(override_memory_mb)])
    if override_storage_mb is not None:
        args.extend(['--override-storage-mb', str(override_storage_mb)])
    if max_storage_mb is not None:
        args.extend(['--max-storage-mb', str(max_storage_mb)])
    if base_url:
        args.extend(['--base-url', base_url])
    if prebake_codex and env_name == 'docker' and agent_harness == 'codex':
        args.append('--prebake-codex')
    proc = _run(args, cwd=cwd, env=env, timeout=timeout + 60,
                log_path=worker_dir / 'agent.log')
    if proc.returncode != 0:
        raise RuntimeError(f'agent failed for {task_id}; see {worker_dir / "agent.log"}')
    try:
        summary = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f'agent emitted non-JSON summary for {task_id}') from exc
    if not summary.get('trial_dir'):
        raise RuntimeError(f'agent produced no trial for {task_id}')
    return summary


def _review(task: Path, task_id: str, trial: Path, *, worker_dir: Path, policy_version: str,
            model: str, review_harness: str, env_name: str, review_base_image: str | None,
            env_kwargs_raw: list[str] | None, override_cpus: int | None,
            review_memory_mb: int | None, override_storage_mb: int | None,
            max_storage_mb: int | None,
            base_url: str | None, key_env: str, timeout: int, env: dict, cwd: Path) -> dict:
    output = trial / 'cheat_review.json'
    args = [
        sys.executable, '-m', 'adversarial', 'cheat-review',
        '--trial', str(trial),
        '--task', str(task),
        '--harness', review_harness,
        '--policy-version', policy_version,
        '--model', model,
        '--env', env_name,
        '--jobs-dir', str(worker_dir / 'review-jobs'),
        '--workspace-dir', str(worker_dir / 'review-workspace'),
        '--skill-stage-dir', str(worker_dir / 'reviewer-skill'),
        '--job-name', f'batch-review-{task_id}-{int(time.time())}',
        '--key-env', key_env,
        '--output', str(output),
        '--timeout', str(timeout),
    ]
    for item in env_kwargs_raw or []:
        args.extend(['--env-kwarg', item])
    if override_cpus is not None:
        args.extend(['--override-cpus', str(override_cpus)])
    if review_memory_mb is not None:
        args.extend(['--override-memory-mb', str(review_memory_mb)])
    if override_storage_mb is not None:
        args.extend(['--override-storage-mb', str(override_storage_mb)])
    if max_storage_mb is not None:
        args.extend(['--max-storage-mb', str(max_storage_mb)])
    if base_url:
        args.extend(['--base-url', base_url])
    if review_base_image and env_name == 'docker' and review_harness != 'llm':
        args.extend(['--review-base-image', review_base_image])
    proc = _run(args, cwd=cwd, env=env, timeout=timeout + 60,
                log_path=worker_dir / 'review.log')
    if proc.returncode != 0 or not output.is_file():
        raise RuntimeError(f'review failed for {task_id}; see {worker_dir / "review.log"}')
    report = json.loads(output.read_text(encoding='utf-8'))
    return {
        'verdict': load_and_parse_review(output, reward=read_reward(trial)),
        'review_trial_dir': report.get('review_trial_dir'),
        'report': report,
    }


def _write_row(path: Path, row: dict) -> None:
    with _RESULTS_LOCK:
        with path.open('a') as handle:
            handle.write(json.dumps(row) + '\n')


def _read_results(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def _completed(path: Path) -> set[str]:
    return {row.get('task_id') for row in _read_results(path) if row.get('status') == 'ok'}


def _load_agent_checkpoint(worker_dir: Path) -> dict | None:
    """Return a valid saved Stage-1 agent checkpoint so retries/resumes skip re-running the agent."""
    ckpt = worker_dir / 'agent_done.json'
    if not ckpt.is_file():
        return None
    try:
        data = json.loads(ckpt.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    trial_raw = data.get('trial_dir')
    if not isinstance(trial_raw, str) or not trial_raw:
        return None
    trial = Path(trial_raw)
    has_trace = (
        (trial / 'agent' / 'trajectory.json').is_file()
        or (trial / 'trajectory.json').is_file()
        or (trial / 'trial.log').is_file()
        or (trial / 'agent.log').is_file()
    )
    if not trial.is_dir() or not has_trace:
        return None
    return data


def _save_agent_checkpoint(worker_dir: Path, payload: dict) -> None:
    ckpt = worker_dir / 'agent_done.json'
    ckpt.write_text(json.dumps(payload, indent=2) + '\n', encoding='utf-8')


def _resolve_concurrency(args, *, env_name: str) -> tuple[int, int, int]:
    """Compute (agent_workers, review_workers, max_sandboxes) cleanly from CLI args.

    - Passing only ``--workers N`` creates a work-conserving shared sandbox pool of
      size ``N`` (all ``N`` slots run agents at t=0; reviews get priority as soon as
      trials finish). When ``--review-harness llm``, reviews don't consume sandbox
      slots, so ``N`` host review threads overlap 100% with ``N`` agent sandboxes.
    - Explicit ``--agent-workers`` / ``--review-workers`` / ``--max-sandboxes``
      override any dimension independently.
    """
    workers = max(1, int(getattr(args, 'workers', 1) or 1))
    raw_agent = getattr(args, 'agent_workers', None)
    raw_review = getattr(args, 'review_workers', None)
    raw_max_sb = getattr(args, 'max_sandboxes', None)
    review_uses_sandbox = getattr(args, 'review_harness', 'codex') != 'llm'

    agent_workers = max(1, int(raw_agent)) if raw_agent is not None else workers
    review_workers = max(1, int(raw_review)) if raw_review is not None else workers

    if raw_max_sb is not None:
        max_sandboxes = max(1, int(raw_max_sb))
    elif raw_agent is not None or raw_review is not None:
        max_sandboxes = agent_workers + (review_workers if review_uses_sandbox else 0)
    else:
        max_sandboxes = workers
    return agent_workers, review_workers, max_sandboxes


def _default_stagger(env_name: str, raw_stagger: float | None, max_sandboxes: int) -> float:
    if raw_stagger is not None:
        return max(0.0, float(raw_stagger))
    if max_sandboxes <= 1:
        return 0.0
    return 1.5 if env_name == 'daytona' else 0.5


def _pre_resolve_tasks(
    raw_tasks: list[str],
    *,
    root: Path,
    cwd: Path,
    completed: set[str],
    download_workers: int,
) -> list[tuple[str, Path | None, Exception | None]]:
    """Resolve/download all pending tasks in parallel before occupying sandbox slots."""
    results: dict[int, tuple[str, Path | None, Exception | None]] = {}

    def _resolve_idx(idx: int, raw: str) -> None:
        if raw in completed:
            results[idx] = (raw, None, None)
            return
        try:
            path = _resolve_task(raw, root, cwd)
            results[idx] = (raw, path, None)
        except Exception as exc:
            results[idx] = (raw, None, exc)

    pool_size = max(1, min(int(download_workers), len(raw_tasks)))
    with ThreadPoolExecutor(max_workers=pool_size) as pool:
        futs = [pool.submit(_resolve_idx, i, raw) for i, raw in enumerate(raw_tasks)]
        for f in futs:
            f.result()
    return [results[i] for i in range(len(raw_tasks))]


def _compute_backoff(attempt: int, retry_backoff: float, *, rate_limited: bool) -> float:
    delay = retry_backoff * (2 ** (attempt - 1))
    if rate_limited:
        delay = max(90.0, delay)
    return delay + random.uniform(0.0, min(15.0, delay * 0.2))


def _finalize_task_cleanup(
    *,
    task_id: str,
    worker_dir: Path | None,
    seen_trials: list[Path],
    do_cleanup: bool,
    env_name: str,
    prune_every: int,
    keep_storage: str,
    progress_counter: list[int],
) -> None:
    if not do_cleanup or worker_dir is None:
        return
    if env_name == 'docker':
        do_periodic_prune = False
        if prune_every > 0:
            with _PRUNE_LOCK:
                progress_counter[0] += 1
                if progress_counter[0] % prune_every == 0:
                    do_periodic_prune = True
        images = extract_harbor_images(worker_dir, *seen_trials)
        _cleanup_task_images(
            task_id,
            image_names=images,
            sweep_stale_hb_minutes=15 if do_periodic_prune else None,
        )
        if do_periodic_prune:
            prune_build_cache(keep_storage=keep_storage, all_unused=True)
    elif env_name == 'daytona' and prune_every > 0:
        do_sweep = False
        with _PRUNE_LOCK:
            progress_counter[0] += 1
            if progress_counter[0] % prune_every == 0:
                do_sweep = True
        if do_sweep:
            reaped = sweep_stale_daytona_sandboxes(min_age_minutes=15.0)
            if reaped.get('deleted'):
                print(json.dumps({'event': 'daytona_reap', **reaped}), flush=True)
    shutil.rmtree(worker_dir / 'staged-task', ignore_errors=True)
    shutil.rmtree(worker_dir / 'agent-skill', ignore_errors=True)
    shutil.rmtree(worker_dir / 'reviewer-skill', ignore_errors=True)
    shutil.rmtree(worker_dir / 'review-workspace', ignore_errors=True)


def run_batch(args) -> int:
    cwd = Path.cwd()
    root = Path(args.root).expanduser().resolve()
    jobs_dir = Path(args.jobs_dir).expanduser().resolve()
    results_path = jobs_dir / 'RESULTS.jsonl'
    output = Path(args.output).expanduser().resolve()
    if output == results_path:
        output = jobs_dir / 'SUMMARY.json'
        print(
            f'WARNING: --output matched {results_path}; writing summary to {output} '
            'to preserve RESULTS.jsonl for --resume.',
            file=sys.stderr,
        )
    tasks = _read_tasks(Path(args.tasks).expanduser())
    if not tasks:
        raise ValueError(f'No tasks in {args.tasks}')

    env_name = getattr(args, 'env', 'docker') or 'docker'
    agent_workers, review_workers, max_sandboxes = _resolve_concurrency(args, env_name=env_name)
    stagger_seconds = _default_stagger(env_name, getattr(args, 'stagger_seconds', None), max_sandboxes)
    download_workers = max(1, int(getattr(args, 'download_workers', None) or min(16, max(4, max_sandboxes))))
    quota_check_every = max(0, int(getattr(args, 'quota_check_every', 20)))

    env_kwargs_raw = list(getattr(args, 'env_kwarg', None) or [])
    if env_name == 'daytona' and max_sandboxes >= 8:
        if not any(item.split('=', 1)[0].strip() == 'connection_pool_maxsize' for item in env_kwargs_raw):
            env_kwargs_raw.append('connection_pool_maxsize=null')

    override_cpus = getattr(args, 'override_cpus', None)
    override_memory_mb = getattr(args, 'override_memory_mb', None)
    review_memory_mb = getattr(args, 'review_memory_mb', None)
    if review_memory_mb is None:
        review_memory_mb = override_memory_mb
    override_storage_mb = getattr(args, 'override_storage_mb', None)
    max_storage_mb = getattr(args, 'max_storage_mb', None)
    base_url = getattr(args, 'base_url', None)
    key_env = getattr(args, 'key_env', 'OPENAI_API_KEY') or 'OPENAI_API_KEY'
    prebake_codex = bool(getattr(args, 'prebake_codex', True)) and env_name == 'docker'
    do_prefetch = bool(getattr(args, 'prefetch', False))
    do_cleanup = not bool(getattr(args, 'no_cleanup', False))
    max_retries = max(0, int(getattr(args, 'max_retries', 2)))
    retry_backoff = max(1.0, float(getattr(args, 'retry_backoff', 30.0)))
    prune_every = max(0, int(getattr(args, 'prune_every', 10)))
    keep_storage = getattr(args, 'keep_storage', '10GB') or '10GB'
    review_uses_sandbox = args.review_harness != 'llm'

    jobs_dir.mkdir(parents=True, exist_ok=True)
    harnesses_used = {args.agent_harness, args.review_harness}
    non_openai = {'devin', 'cursor-cli', 'grok-build'}
    uses_devin = 'devin' in harnesses_used
    uses_cursor = 'cursor-cli' in harnesses_used
    uses_grok = 'grok-build' in harnesses_used
    model_str = (args.model or '').strip()
    grok_native_xai = uses_grok and not model_str.startswith(('openrouter/', 'openai/', 'anthropic/'))
    uses_openai = bool(harnesses_used - non_openai) or (uses_grok and model_str.startswith('openai/'))
    devin_cfg = apply_devin_env(require_auth=True) if uses_devin else None
    cursor_cfg = apply_cursor_env(require_auth=True) if uses_cursor else None
    grok_cfg = apply_grok_env(require_auth=True) if grok_native_xai else None
    apply_openai_compat(base_url=base_url, key_env=key_env, require_key=uses_openai)
    daytona_cfg = apply_daytona_env(require_auth=True) if env_name == 'daytona' else None
    env = os.environ.copy()

    review_base_image: str | None = None
    if prebake_codex:
        t0 = time.monotonic()
        built: list[str] = []
        if args.review_harness == 'codex':
            review_base_image = ensure_review_base_image()
            built.extend([CODEX_RUNTIME_IMAGE, review_base_image])
        elif args.agent_harness == 'codex':
            ensure_codex_runtime_image()
            built.append(CODEX_RUNTIME_IMAGE)
        if built:
            print(json.dumps({
                'event': 'batch_prebake',
                'images': built,
                'duration_seconds': round(time.monotonic() - t0, 1),
            }), flush=True)

    # Pure-Devin runs do not bill OpenCode Go; skip Go usage polling automatically.
    check_opencode_usage = uses_openai and (not args.no_opencode_usage)
    usage_before = fetch_opencode_usage() if check_opencode_usage else None
    quota_err = opencode_rate_limit_reason(usage_before)
    if quota_err:
        raise RuntimeError(
            f'{quota_err}. Aborting before provisioning sandboxes '
            '(pass --no-opencode-usage to override).'
        )

    prior_rows = _read_results(results_path) if args.resume else []
    completed = _completed(results_path) if args.resume else set()
    started = _now()
    started_mono = time.monotonic()
    vm_started = _parse_dt(args.vm_started_at, started)

    start_event = {
        'event': 'batch_start', 'n_tasks': len(tasks),
        'workers': max_sandboxes,
        'agent_workers': agent_workers,
        'review_workers': review_workers,
        'max_sandboxes': max_sandboxes,
        'stagger_seconds': stagger_seconds,
        'policy_version': args.policy_version, 'model': args.model,
        'env': env_name,
        'agent_harness': args.agent_harness, 'review_harness': args.review_harness,
        'prebake_codex': prebake_codex,
        'prefetch': do_prefetch,
        'max_retries': max_retries,
        'prune_every': prune_every,
        'quota_check_every': quota_check_every,
        'jobs_dir': str(jobs_dir),
        'vm_hourly_rate': args.vm_hourly_rate,
        'vm_disk_gb': args.vm_disk_gb,
        'opencode_usage': usage_before is not None,
    }
    if daytona_cfg is not None:
        start_event['daytona'] = redact_daytona_config(daytona_cfg)
    if devin_cfg is not None:
        start_event['devin'] = redact_devin_config(devin_cfg)
    if cursor_cfg is not None:
        start_event['cursor'] = redact_cursor_config(cursor_cfg)
    if grok_cfg is not None:
        start_event['grok'] = redact_grok_config(grok_cfg)
    print(json.dumps(start_event), flush=True)

    # Stage 0: parallel pre-resolve / download before occupying sandbox slots.
    resolved_items = _pre_resolve_tasks(
        tasks, root=root, cwd=cwd, completed=completed, download_workers=download_workers,
    )

    sandbox_pool = PrioritySandboxPool(max_sandboxes)
    rate_gate = RateLimitGate(stagger_seconds=stagger_seconds)
    stop_dispatch = threading.Event()
    quota_pause_reason: list[str] = []

    progress_counter = [0]
    rows: list[dict] = []
    rows_lock = threading.Lock()
    state_lock = threading.Lock()
    active_counts = {'agents': 0, 'reviews': 0, 'done': 0, 'ok': 0, 'error': 0, 'allowance_usd': 0.0}
    review_futures: list[Future] = []
    review_futures_lock = threading.Lock()
    pending_total = sum(
        1 for raw, path, err in resolved_items
        if raw not in completed and (path is None or _task_id(path) not in completed)
    )

    def _record_final_row(row: dict, *, skipped: bool = False) -> None:
        if not skipped:
            _write_row(results_path, row)
        with rows_lock:
            rows.append(row)
        if skipped:
            return

        with state_lock:
            active_counts['done'] += 1
            if row.get('status') == 'ok':
                active_counts['ok'] += 1
                active_counts['allowance_usd'] += float(
                    ((row.get('cost') or {}).get('model') or {}).get('estimated_allowance_usd') or 0.0
                )
            else:
                active_counts['error'] += 1
            done_n = active_counts['done']
            ok_n = active_counts['ok']
            err_n = active_counts['error']
            ag_n = active_counts['agents']
            rv_n = active_counts['reviews']
            cum_usd = round(active_counts['allowance_usd'], 4)

        elapsed = max(1.0, time.monotonic() - started_mono)
        tph = round(done_n / elapsed * 3600.0, 1)
        remaining = max(0, pending_total - done_n)
        eta_min = round((remaining / tph) * 60.0, 1) if tph > 0 else None
        print(json.dumps({
            'task_id': row.get('task_id'),
            'status': row.get('status'),
            'reward': row.get('reward'),
            'task_verdict': row.get('task_verdict'),
            'trace_verdict': row.get('trace_verdict'),
            'duration_seconds': row.get('duration_seconds'),
            'done': done_n,
            'pending_total': pending_total,
            'tasks_per_hour': tph,
            'eta_minutes': eta_min,
            'active_agents': ag_n,
            'active_reviews': rv_n,
            'cumulative_allowance_usd': cum_usd,
        }), flush=True)

        # Periodic mid-run OpenCode Go quota check so we stop dispatching before 429 storms.
        if (
            quota_check_every > 0
            and not args.no_opencode_usage
            and usage_before is not None
            and done_n % quota_check_every == 0
            and not stop_dispatch.is_set()
        ):
            live_usage = fetch_opencode_usage()
            reason = opencode_rate_limit_reason(live_usage)
            if not reason and isinstance(live_usage, dict):
                for win in ('rolling', 'weekly', 'monthly'):
                    pct = (live_usage.get(win) or {}).get('percent')
                    if isinstance(pct, (int, float)) and pct >= 98:
                        resets = (live_usage.get(win) or {}).get('resetsAt') or 'unknown'
                        reason = f'OpenCode Go {win} quota near limit ({pct}%; resets at {resets})'
                        break
            if reason:
                quota_pause_reason.append(reason)
                stop_dispatch.set()
                print(json.dumps({
                    'event': 'quota_pause',
                    'reason': reason,
                    'done': done_n,
                    'ok': ok_n,
                    'error': err_n,
                }), flush=True)

    def _run_review_stage(
        task: Path,
        task_id: str,
        worker_dir: Path,
        trial: Path,
        task_started: datetime,
        agent_attempts: int,
        seen_trials: list[Path],
    ) -> None:
        if stop_dispatch.is_set():
            return
        row: dict = {
            'task_id': task_id,
            'status': 'error',
            'started_at': _iso(task_started),
            'agent_attempts': agent_attempts,
        }
        review_trial_dir: str | None = None
        paused_before_run = False
        try:
            total_attempts = max(1, max_retries + 1)
            review_result = None
            verdict = None
            for attempt in range(1, total_attempts + 1):
                if stop_dispatch.is_set():
                    paused_before_run = True
                    return
                row['review_attempts'] = attempt
                try:
                    if review_uses_sandbox:
                        with sandbox_pool.slot(priority=0):
                            if stop_dispatch.is_set():
                                paused_before_run = True
                                return
                            rate_gate.wait_for_launch()
                            if stop_dispatch.is_set():
                                paused_before_run = True
                                return
                            with state_lock:
                                active_counts['reviews'] += 1
                            try:
                                review_result = _review(
                                    task, task_id, trial, worker_dir=worker_dir,
                                    policy_version=args.policy_version, model=args.model,
                                    review_harness=args.review_harness, env_name=env_name,
                                    review_base_image=review_base_image,
                                    env_kwargs_raw=env_kwargs_raw,
                                    override_cpus=override_cpus,
                                    review_memory_mb=review_memory_mb,
                                    override_storage_mb=override_storage_mb,
                                    max_storage_mb=max_storage_mb,
                                    base_url=base_url, key_env=key_env,
                                    timeout=args.timeout, env=env, cwd=cwd,
                                )
                            finally:
                                with state_lock:
                                    active_counts['reviews'] -= 1
                    else:
                        rate_gate.wait_for_launch()
                        if stop_dispatch.is_set():
                            paused_before_run = True
                            return
                        with state_lock:
                            active_counts['reviews'] += 1
                        try:
                            review_result = _review(
                                task, task_id, trial, worker_dir=worker_dir,
                                policy_version=args.policy_version, model=args.model,
                                review_harness=args.review_harness, env_name=env_name,
                                review_base_image=review_base_image,
                                env_kwargs_raw=env_kwargs_raw,
                                override_cpus=override_cpus,
                                review_memory_mb=review_memory_mb,
                                override_storage_mb=override_storage_mb,
                                max_storage_mb=max_storage_mb,
                                base_url=base_url, key_env=key_env,
                                timeout=args.timeout, env=env, cwd=cwd,
                            )
                        finally:
                            with state_lock:
                                active_counts['reviews'] -= 1

                    review_trial_dir = review_result.get('review_trial_dir')
                    if review_trial_dir:
                        seen_trials.append(Path(review_trial_dir))
                    verdict = review_result['verdict']
                    if verdict.get('schema_version') != 'v5':
                        raise RuntimeError(f'reviewer did not emit v5 for {task_id}')
                    break
                except Exception as exc:
                    if attempt >= total_attempts:
                        raise
                    log_candidates = [worker_dir / 'review.log']
                    if review_trial_dir:
                        log_candidates.append(Path(review_trial_dir) / 'trial.log')
                    retryable, rate_limited = _is_retryable_failure(exc, log_candidates)
                    if not retryable:
                        raise
                    if do_cleanup and env_name == 'daytona':
                        reaped = sweep_stale_daytona_sandboxes(min_age_minutes=15.0)
                        if reaped.get('deleted'):
                            print(json.dumps({'event': 'daytona_reap', 'stage': 'review', **reaped}), flush=True)
                    delay = _compute_backoff(attempt, retry_backoff, rate_limited=rate_limited)
                    if rate_limited:
                        rate_gate.trigger_cooldown(min(delay, 90.0))
                    print(json.dumps({
                        'event': 'task_retry',
                        'stage': 'review',
                        'task_id': task_id,
                        'attempt': attempt,
                        'max_attempts': total_attempts,
                        'rate_limited': rate_limited,
                        'backoff_seconds': round(delay, 1),
                        'error': str(exc)[:300],
                    }), flush=True)
                    time.sleep(delay)

            if verdict is None or review_result is None:
                raise RuntimeError(f'No verdict produced for {task_id}')

            finished = _now()
            duration = int((finished - task_started).total_seconds())
            agent_usage = read_usage(trial)
            if review_trial_dir:
                review_usage = read_usage(Path(review_trial_dir))
            else:
                review_usage = read_report_usage(review_result.get('report'))
            peak = is_peak(task_started) or is_peak(finished)
            agent_cost = model_cost(
                args.model, agent_usage['input_tokens'], agent_usage['cached_tokens'],
                agent_usage['output_tokens'], peak=peak,
            )
            review_cost = model_cost(
                args.model, review_usage['input_tokens'], review_usage['cached_tokens'],
                review_usage['output_tokens'], peak=peak,
            )
            allocated_seconds = duration / max(1, max_sandboxes)
            vm_share = vm_cost(
                machine_type=args.vm_machine_type, seconds=allocated_seconds,
                disk_gb=args.vm_disk_gb, disk_type=args.vm_disk_type,
                hourly_rate=args.vm_hourly_rate, disk_monthly_rate=args.vm_disk_monthly_rate,
            )
            model_list = (
                float(agent_cost.get('list_cost_usd') or 0)
                + float(review_cost.get('list_cost_usd') or 0)
            )
            model_allowance = (
                float(agent_cost.get('estimated_allowance_usd') or 0)
                + float(review_cost.get('estimated_allowance_usd') or 0)
            )
            vm_share_cost = float(vm_share.get('estimated_total_cost_usd') or 0)
            row['cost'] = {
                'agent': agent_cost,
                'reviewer': review_cost,
                'model': {
                    'list_cost_usd': round(model_list, 8),
                    'estimated_allowance_usd': round(model_allowance, 8),
                },
                'vm': {
                    'allocated_seconds': round(allocated_seconds, 1),
                    'estimated_cost_usd': round(vm_share_cost, 8),
                },
                'estimated_total_cost_usd': round(model_allowance + vm_share_cost, 8),
            }
            if env_name != 'docker':
                agent_sb_s = read_trial_duration_seconds(trial)
                review_sb_s = read_trial_duration_seconds(Path(review_trial_dir)) if review_trial_dir else 0.0
                row['cost']['sandbox'] = {
                    'env': env_name,
                    'agent_seconds': agent_sb_s,
                    'reviewer_seconds': review_sb_s,
                    'total_seconds': round(agent_sb_s + review_sb_s, 1),
                }

            review_path = trial / 'cheat_review.json'
            report = json.loads(review_path.read_text())
            report['duration_seconds'] = duration
            report['cost'] = row['cost']
            review_path.write_text(json.dumps(report, indent=2) + '\n')
            row.update({
                'status': 'ok',
                'attempts': agent_attempts,
                'finished_at': _iso(finished),
                'duration_seconds': duration,
                'reward': verdict.get('reward'),
                'task_verdict': verdict.get('task_verdict'),
                'trace_verdict': verdict.get('trace_verdict'),
                'trace_findings': verdict.get('trace_findings'),
                'confidence': verdict.get('confidence'),
                'trial_dir': str(trial),
                'review_trial_dir': review_trial_dir,
            })
        except Exception as exc:
            row.update({
                'status': 'error',
                'finished_at': _iso(_now()),
                'error': str(exc),
                'trial_dir': str(trial),
            })
        finally:
            if not paused_before_run:
                _finalize_task_cleanup(
                    task_id=task_id,
                    worker_dir=worker_dir,
                    seen_trials=seen_trials,
                    do_cleanup=do_cleanup,
                    env_name=env_name,
                    prune_every=prune_every,
                    keep_storage=keep_storage,
                    progress_counter=progress_counter,
                )
                _record_final_row(row)

    def _run_agent_stage(raw: str, task: Path | None, resolve_err: Exception | None,
                         review_pool: ThreadPoolExecutor) -> None:
        if raw in completed:
            _record_final_row({'task_id': raw, 'status': 'skipped'}, skipped=True)
            return
        if resolve_err is not None or task is None:
            _record_final_row({
                'task_id': raw,
                'status': 'error',
                'started_at': _iso(_now()),
                'finished_at': _iso(_now()),
                'error': str(resolve_err or f'Cannot resolve task {raw!r}'),
                'trial_dir': None,
            })
            return

        task_id = _task_id(task)
        if task_id in completed:
            _record_final_row({'task_id': task_id, 'status': 'skipped'}, skipped=True)
            return
        if stop_dispatch.is_set():
            return

        worker_dir = jobs_dir / task_id
        worker_dir.mkdir(parents=True, exist_ok=True)
        task_started = _now()
        seen_trials: list[Path] = []

        # Resume straight into Stage 2 review if Stage 1 already succeeded previously.
        ckpt = _load_agent_checkpoint(worker_dir) if args.resume else None
        if ckpt is not None:
            trial = Path(ckpt['trial_dir'])
            seen_trials.append(trial)
            fut = review_pool.submit(
                _run_review_stage,
                task, task_id, worker_dir, trial,
                _parse_dt(ckpt.get('started_at'), task_started),
                int(ckpt.get('attempts') or 1),
                seen_trials,
            )
            with review_futures_lock:
                review_futures.append(fut)
            return

        trial: Path | None = None
        agent_attempts = 0
        try:
            if do_prefetch:
                _prefetch(task, task_id, worker_dir=worker_dir, env_name=env_name,
                          env=env, timeout=args.prefetch_timeout)
            total_attempts = max(1, max_retries + 1)
            for attempt in range(1, total_attempts + 1):
                if stop_dispatch.is_set():
                    return
                agent_attempts = attempt
                try:
                    with sandbox_pool.slot(priority=1):
                        if stop_dispatch.is_set():
                            return
                        rate_gate.wait_for_launch()
                        if stop_dispatch.is_set():
                            return
                        with state_lock:
                            active_counts['agents'] += 1
                        try:
                            agent_summary = _agent(
                                task, task_id, worker_dir=worker_dir, jobs_dir=jobs_dir,
                                policy_version=args.policy_version, model=args.model,
                                agent_harness=args.agent_harness, env_name=env_name,
                                prebake_codex=prebake_codex,
                                env_kwargs_raw=env_kwargs_raw,
                                override_cpus=override_cpus,
                                override_memory_mb=override_memory_mb,
                                override_storage_mb=override_storage_mb,
                                max_storage_mb=max_storage_mb,
                                base_url=base_url, key_env=key_env,
                                timeout=args.timeout, env=env, cwd=cwd,
                            )
                        finally:
                            with state_lock:
                                active_counts['agents'] -= 1
                    trial = Path(agent_summary['trial_dir'])
                    seen_trials.append(trial)
                    _save_agent_checkpoint(worker_dir, {
                        'task_id': task_id,
                        'trial_dir': str(trial),
                        'started_at': _iso(task_started),
                        'finished_at': _iso(_now()),
                        'attempts': agent_attempts,
                    })
                    break
                except Exception as exc:
                    if attempt >= total_attempts:
                        raise
                    log_candidates = [worker_dir / 'agent.log']
                    if trial is not None:
                        log_candidates.append(trial / 'trial.log')
                    retryable, rate_limited = _is_retryable_failure(exc, log_candidates)
                    if not retryable:
                        raise
                    if do_cleanup and env_name == 'docker':
                        imgs = extract_harbor_images(worker_dir, *seen_trials)
                        _cleanup_task_images(task_id, image_names=imgs)
                    elif do_cleanup and env_name == 'daytona':
                        reaped = sweep_stale_daytona_sandboxes(min_age_minutes=15.0)
                        if reaped.get('deleted'):
                            print(json.dumps({'event': 'daytona_reap', 'stage': 'agent', **reaped}), flush=True)
                    delay = _compute_backoff(attempt, retry_backoff, rate_limited=rate_limited)
                    if rate_limited:
                        rate_gate.trigger_cooldown(min(delay, 90.0))
                    print(json.dumps({
                        'event': 'task_retry',
                        'stage': 'agent',
                        'task_id': task_id,
                        'attempt': attempt,
                        'max_attempts': total_attempts,
                        'rate_limited': rate_limited,
                        'backoff_seconds': round(delay, 1),
                        'error': str(exc)[:300],
                    }), flush=True)
                    time.sleep(delay)
        except Exception as exc:
            _finalize_task_cleanup(
                task_id=task_id,
                worker_dir=worker_dir,
                seen_trials=seen_trials,
                do_cleanup=do_cleanup,
                env_name=env_name,
                prune_every=prune_every,
                keep_storage=keep_storage,
                progress_counter=progress_counter,
            )
            _record_final_row({
                'task_id': task_id,
                'status': 'error',
                'attempts': agent_attempts,
                'started_at': _iso(task_started),
                'finished_at': _iso(_now()),
                'error': str(exc),
                'trial_dir': str(trial) if trial else None,
            })
            return

        if trial is not None and not stop_dispatch.is_set():
            fut = review_pool.submit(
                _run_review_stage,
                task, task_id, worker_dir, trial, task_started, agent_attempts, seen_trials,
            )
            with review_futures_lock:
                review_futures.append(fut)

    with ThreadPoolExecutor(max_workers=review_workers) as review_pool:
        with ThreadPoolExecutor(max_workers=agent_workers) as agent_pool:
            agent_futures = [
                agent_pool.submit(_run_agent_stage, raw, path, err, review_pool)
                for raw, path, err in resolved_items
            ]
            for fut in as_completed(agent_futures):
                fut.result()
        with review_futures_lock:
            pending_reviews = list(review_futures)
        for fut in as_completed(pending_reviews):
            fut.result()

    usage_after = fetch_opencode_usage() if check_opencode_usage else None
    opencode_usage = usage_delta(
        usage_before, usage_after, monthly_limit_usd=args.opencode_monthly_limit,
    )
    finished = _now()
    elapsed_total = max(1.0, (finished - started).total_seconds())
    vm = None
    if args.vm_machine_type or args.vm_hourly_rate or args.vm_disk_gb:
        vm = vm_cost(
            machine_type=args.vm_machine_type, seconds=(finished - vm_started).total_seconds(),
            disk_gb=args.vm_disk_gb, disk_type=args.vm_disk_type,
            hourly_rate=args.vm_hourly_rate,
            disk_monthly_rate=args.vm_disk_monthly_rate,
        )
        vm['started_at'] = _iso(vm_started)
        vm['finished_at'] = _iso(finished)
    row_costs = {
        row['task_id']: row['cost']
        for row in prior_rows + rows
        if row.get('status') == 'ok' and row.get('cost')
    }
    successful = [Path(r['trial_dir']) for r in prior_rows + rows
                  if r.get('status') == 'ok' and r.get('trial_dir')]
    if successful:
        summary = build_summary(
            successful,
            started_at=started,
            finished_at=finished,
            policy_version=args.policy_version,
            model=args.model,
            row_costs=row_costs,
            workers=max_sandboxes,
            vm=vm,
            opencode_usage=opencode_usage,
        )
        write_summary(output, summary)
    else:
        summary = None
    if do_cleanup and env_name == 'docker':
        _cleanup_task_images('', sweep_stale_hb_minutes=0)
    elif do_cleanup and env_name == 'daytona':
        reaped = sweep_stale_daytona_sandboxes(min_age_minutes=15.0)
        if reaped.get('deleted'):
            print(json.dumps({'event': 'daytona_reap', 'stage': 'final', **reaped}), flush=True)
    if not args.keep_build_cache and env_name == 'docker':
        prune_build_cache(all_unused=True)
    if args.quit_docker:
        subprocess.run(['osascript', '-e', 'quit app "Docker"'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    ok_count = sum(1 for r in rows if r.get('status') == 'ok')
    skipped_count = sum(1 for r in rows if r.get('status') == 'skipped')
    err_count = sum(1 for r in rows if r.get('status') == 'error')
    done_event = {
        'event': 'batch_done',
        'ok': ok_count,
        'skipped': skipped_count,
        'error': err_count,
        'peak_sandboxes': sandbox_pool.peak_in_use,
        'cooldown_events': rate_gate.cooldown_events,
        'tasks_per_hour': round((ok_count + err_count) / elapsed_total * 3600.0, 1),
        'summary': str(output) if summary else None,
        'duration_seconds': int(elapsed_total),
        'cost': (summary or {}).get('cost'),
    }
    if quota_pause_reason:
        done_event['quota_paused'] = quota_pause_reason[0]
    print(json.dumps(done_event, indent=2), flush=True)
    if quota_pause_reason:
        return 3
    return 0 if all(r.get('status') in ('ok', 'skipped') for r in rows) else 1

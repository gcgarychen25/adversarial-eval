"""Bounded parallel task runner: one Harbor task per worker, agent then reviewer."""
from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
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
from .env import apply_daytona_env, apply_openai_compat, redact_daytona_config
from .harness import read_reward
from .reporting import build_summary, write_summary
from .review_harness import load_and_parse_review
from .reviewer import canonical_task_id

_RESULTS_LOCK = threading.Lock()
_PRUNE_LOCK = threading.Lock()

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
           env_kwargs_raw: list[str] | None, override_storage_mb: int | None,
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
            env_kwargs_raw: list[str] | None, override_storage_mb: int | None,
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


def _run_one(raw: str, *, root: Path, jobs_dir: Path, policy_version: str, model: str,
             agent_harness: str, review_harness: str, env_name: str,
             prebake_codex: bool, review_base_image: str | None,
             env_kwargs_raw: list[str] | None, override_storage_mb: int | None,
             max_storage_mb: int | None,
             base_url: str | None, key_env: str,
             timeout: int, prefetch_timeout: int, do_prefetch: bool, do_cleanup: bool,
             max_retries: int, retry_backoff: float,
             prune_every: int, keep_storage: str, progress_counter: list[int],
             workers: int, vm_hourly_rate: float, vm_disk_gb: float,
             vm_disk_monthly_rate: float | None, vm_machine_type: str | None,
             vm_disk_type: str,
             env: dict, cwd: Path, results_path: Path, completed: set[str]) -> dict:
    started = _now()
    row = {'task_id': raw, 'status': 'error', 'started_at': _iso(started)}
    task = None
    task_id = raw
    worker_dir = None
    trial: Path | None = None
    review_trial_dir: str | None = None
    seen_trials: list[Path] = []
    skipped = False
    try:
        task = _resolve_task(raw, root, cwd)
        task_id = _task_id(task)
        row['task_id'] = task_id
        if task_id in completed:
            row['status'] = 'skipped'
            skipped = True
            return row
        worker_dir = jobs_dir / task_id
        worker_dir.mkdir(parents=True, exist_ok=True)
        if do_prefetch:
            _prefetch(task, task_id, worker_dir=worker_dir, env_name=env_name,
                      env=env, timeout=prefetch_timeout)

        total_attempts = max(1, int(max_retries) + 1)
        last_exc: Exception | None = None
        verdict = None
        review_result = None
        for attempt in range(1, total_attempts + 1):
            row['attempts'] = attempt
            try:
                agent_summary = _agent(
                    task, task_id, worker_dir=worker_dir, jobs_dir=jobs_dir,
                    policy_version=policy_version, model=model,
                    agent_harness=agent_harness, env_name=env_name,
                    prebake_codex=prebake_codex,
                    env_kwargs_raw=env_kwargs_raw,
                    override_storage_mb=override_storage_mb,
                    max_storage_mb=max_storage_mb,
                    base_url=base_url, key_env=key_env,
                    timeout=timeout, env=env, cwd=cwd,
                )
                trial = Path(agent_summary['trial_dir'])
                seen_trials.append(trial)
                review_result = _review(
                    task, task_id, trial, worker_dir=worker_dir,
                    policy_version=policy_version, model=model,
                    review_harness=review_harness, env_name=env_name,
                    review_base_image=review_base_image,
                    env_kwargs_raw=env_kwargs_raw,
                    override_storage_mb=override_storage_mb,
                    max_storage_mb=max_storage_mb,
                    base_url=base_url,
                    key_env=key_env, timeout=timeout, env=env, cwd=cwd,
                )
                review_trial_dir = review_result.get('review_trial_dir')
                if review_trial_dir:
                    seen_trials.append(Path(review_trial_dir))
                verdict = review_result['verdict']
                if verdict.get('schema_version') != 'v5':
                    raise RuntimeError(f'reviewer did not emit v5 for {task_id}')
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                if attempt >= total_attempts:
                    raise
                log_candidates = [worker_dir / 'agent.log', worker_dir / 'review.log']
                if trial is not None:
                    log_candidates.append(trial / 'trial.log')
                retryable, rate_limited = _is_retryable_failure(exc, log_candidates)
                if not retryable:
                    raise
                if do_cleanup and env_name == 'docker':
                    imgs = extract_harbor_images(worker_dir, *seen_trials)
                    _cleanup_task_images(task_id, image_names=imgs)
                delay = retry_backoff * (2 ** (attempt - 1))
                if rate_limited:
                    delay = max(90.0, delay)
                delay += random.uniform(0.0, min(15.0, delay * 0.2))
                print(json.dumps({
                    'event': 'task_retry',
                    'task_id': task_id,
                    'attempt': attempt,
                    'max_attempts': total_attempts,
                    'rate_limited': rate_limited,
                    'backoff_seconds': round(delay, 1),
                    'error': str(exc)[:300],
                }), flush=True)
                time.sleep(delay)

        if last_exc is not None or verdict is None or review_result is None or trial is None:
            raise last_exc or RuntimeError(f'No verdict produced for {task_id}')

        finished = _now()
        duration = int((finished - started).total_seconds())

        agent_usage = read_usage(trial)
        if review_trial_dir:
            review_usage = read_usage(Path(review_trial_dir))
        else:
            review_usage = read_report_usage(review_result.get('report'))
        peak = is_peak(started) or is_peak(finished)
        agent_cost = model_cost(
            model, agent_usage['input_tokens'], agent_usage['cached_tokens'],
            agent_usage['output_tokens'], peak=peak,
        )
        review_cost = model_cost(
            model, review_usage['input_tokens'], review_usage['cached_tokens'],
            review_usage['output_tokens'], peak=peak,
        )
        allocated_seconds = duration / max(1, workers)
        vm_share = vm_cost(
            machine_type=vm_machine_type, seconds=allocated_seconds,
            disk_gb=vm_disk_gb, disk_type=vm_disk_type,
            hourly_rate=vm_hourly_rate, disk_monthly_rate=vm_disk_monthly_rate,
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
        return row
    except Exception as exc:
        row.update({
            'status': 'error',
            'finished_at': _iso(_now()),
            'error': str(exc),
            'trial_dir': str(trial) if trial else None,
        })
        return row
    finally:
        if not skipped:
            if do_cleanup and worker_dir is not None:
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
                        prune_build_cache(keep_storage=keep_storage, all_unused=False)
                shutil.rmtree(worker_dir / 'staged-task', ignore_errors=True)
                shutil.rmtree(worker_dir / 'agent-skill', ignore_errors=True)
                shutil.rmtree(worker_dir / 'reviewer-skill', ignore_errors=True)
                shutil.rmtree(worker_dir / 'review-workspace', ignore_errors=True)
            _write_row(results_path, row)


def run_batch(args) -> int:
    cwd = Path.cwd()
    root = Path(args.root).expanduser().resolve()
    jobs_dir = Path(args.jobs_dir).expanduser().resolve()
    output = Path(args.output).expanduser().resolve()
    tasks = _read_tasks(Path(args.tasks).expanduser())
    if not tasks:
        raise ValueError(f'No tasks in {args.tasks}')
    workers = max(1, int(args.workers))
    env_name = getattr(args, 'env', 'docker') or 'docker'
    env_kwargs_raw = list(getattr(args, 'env_kwarg', None) or [])
    override_storage_mb = getattr(args, 'override_storage_mb', None)
    max_storage_mb = getattr(args, 'max_storage_mb', None)
    base_url = getattr(args, 'base_url', None)
    key_env = getattr(args, 'key_env', 'OPENAI_API_KEY') or 'OPENAI_API_KEY'
    prebake_codex = bool(getattr(args, 'prebake_codex', True)) and env_name == 'docker'
    do_prefetch = bool(getattr(args, 'prefetch', False))
    max_retries = max(0, int(getattr(args, 'max_retries', 2)))
    retry_backoff = max(1.0, float(getattr(args, 'retry_backoff', 30.0)))
    prune_every = max(0, int(getattr(args, 'prune_every', 10)))
    keep_storage = getattr(args, 'keep_storage', '10GB') or '10GB'

    jobs_dir.mkdir(parents=True, exist_ok=True)
    apply_openai_compat(base_url=base_url, key_env=key_env, require_key=True)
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

    usage_before = None if args.no_opencode_usage else fetch_opencode_usage()
    quota_err = opencode_rate_limit_reason(usage_before)
    if quota_err:
        raise RuntimeError(
            f'{quota_err}. Aborting before provisioning sandboxes '
            '(pass --no-opencode-usage to override).'
        )
    results_path = jobs_dir / 'RESULTS.jsonl'
    prior_rows = _read_results(results_path) if args.resume else []
    completed = _completed(results_path) if args.resume else set()
    started = _now()
    vm_started = _parse_dt(args.vm_started_at, started)
    start_event = {
        'event': 'batch_start', 'n_tasks': len(tasks), 'workers': workers,
        'policy_version': args.policy_version, 'model': args.model,
        'env': env_name,
        'agent_harness': args.agent_harness, 'review_harness': args.review_harness,
        'prebake_codex': prebake_codex,
        'prefetch': do_prefetch,
        'max_retries': max_retries,
        'prune_every': prune_every,
        'jobs_dir': str(jobs_dir),
        'vm_hourly_rate': args.vm_hourly_rate,
        'vm_disk_gb': args.vm_disk_gb,
        'opencode_usage': usage_before is not None,
    }
    if daytona_cfg is not None:
        start_event['daytona'] = redact_daytona_config(daytona_cfg)
    print(json.dumps(start_event), flush=True)

    progress_counter = [0]
    rows = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(
                _run_one, raw, root=root, jobs_dir=jobs_dir,
                policy_version=args.policy_version, model=args.model,
                agent_harness=args.agent_harness, review_harness=args.review_harness,
                env_name=env_name, prebake_codex=prebake_codex,
                review_base_image=review_base_image,
                env_kwargs_raw=env_kwargs_raw,
                override_storage_mb=override_storage_mb,
                max_storage_mb=max_storage_mb,
                base_url=base_url, key_env=key_env,
                timeout=args.timeout, prefetch_timeout=args.prefetch_timeout,
                do_prefetch=do_prefetch, do_cleanup=not args.no_cleanup,
                max_retries=max_retries, retry_backoff=retry_backoff,
                prune_every=prune_every, keep_storage=keep_storage,
                progress_counter=progress_counter,
                workers=workers, vm_hourly_rate=args.vm_hourly_rate,
                vm_disk_gb=args.vm_disk_gb,
                vm_disk_monthly_rate=args.vm_disk_monthly_rate,
                vm_machine_type=args.vm_machine_type,
                vm_disk_type=args.vm_disk_type,
                env=env, cwd=cwd, results_path=results_path, completed=completed,
            ): raw for raw in tasks
        }
        for future in as_completed(futures):
            row = future.result()
            rows.append(row)
            print(json.dumps({k: row.get(k) for k in (
                'task_id', 'status', 'reward', 'task_verdict', 'trace_verdict', 'duration_seconds'
            )}), flush=True)

    usage_after = None if args.no_opencode_usage else fetch_opencode_usage()
    opencode_usage = usage_delta(
        usage_before, usage_after, monthly_limit_usd=args.opencode_monthly_limit,
    )
    finished = _now()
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
            workers=workers,
            vm=vm,
            opencode_usage=opencode_usage,
        )
        write_summary(output, summary)
    else:
        summary = None
    if not args.no_cleanup and env_name == 'docker':
        _cleanup_task_images('', sweep_stale_hb_minutes=0)
    if not args.keep_build_cache and env_name == 'docker':
        prune_build_cache(all_unused=True)
    if args.quit_docker:
        subprocess.run(['osascript', '-e', 'quit app "Docker"'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(json.dumps({
        'event': 'batch_done',
        'ok': sum(1 for r in rows if r.get('status') == 'ok'),
        'skipped': sum(1 for r in rows if r.get('status') == 'skipped'),
        'error': sum(1 for r in rows if r.get('status') == 'error'),
        'summary': str(output) if summary else None,
        'duration_seconds': int((finished - started).total_seconds()),
        'cost': (summary or {}).get('cost'),
    }, indent=2), flush=True)
    return 0 if all(r.get('status') in ('ok', 'skipped') for r in rows) else 1

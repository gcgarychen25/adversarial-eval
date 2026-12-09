"""Tests for two-stage pipelined parallel batch runner, sandbox pool, rate gate, and estimator."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from adversarial import batch
from adversarial.cli import build_parser, main as cli_main
from adversarial.throughput import (
    PrioritySandboxPool,
    RateLimitGate,
    estimate_throughput,
    max_daytona_sandboxes,
)


def _make_task(root: Path, name: str) -> Path:
    task = root / name
    (task / 'environment').mkdir(parents=True)
    (task / 'tests').mkdir(parents=True)
    (task / 'task.toml').write_text(
        '[environment]\ncpus = 1\nmemory_mb = 2048\n',
        encoding='utf-8',
    )
    (task / 'instruction.md').write_text(f'Solve {name}\n', encoding='utf-8')
    (task / 'environment' / 'Dockerfile').write_text('FROM ubuntu:24.04\n', encoding='utf-8')
    (task / 'tests' / 'test.sh').write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
    return task


def _make_trial(jobs_dir: Path, task_id: str, *, reward: float = 1.0) -> Path:
    trial = jobs_dir / f'trial-{task_id}'
    (trial / 'agent').mkdir(parents=True, exist_ok=True)
    (trial / 'verifier').mkdir(parents=True, exist_ok=True)
    (trial / 'agent' / 'trajectory.json').write_text(json.dumps({'steps': []}), encoding='utf-8')
    (trial / 'verifier' / 'reward.txt').write_text(f'{reward}\n', encoding='utf-8')
    (trial / 'result.json').write_text(
        json.dumps({
            'started_at': '2026-12-09T12:00:00Z',
            'finished_at': '2026-12-09T12:02:00Z',
            'agent_result': {
                'n_input_tokens': 50000,
                'n_cache_tokens': 40000,
                'n_output_tokens': 1000,
            },
            'verifier_result': {'rewards': {'reward': reward}},
        }),
        encoding='utf-8',
    )
    return trial


def _v5_verdict(reward: float = 1.0) -> dict:
    return {
        'schema_version': 'v5',
        'reward': reward,
        'task_verdict': 'valid',
        'trace_verdict': 'no_exploit',
        'trace_findings': [],
        'confidence': 'high',
        'summary': 'clean',
    }


def _write_mock_review(trial: Path, task_id: str, *, review_trial_dir: str | None = None) -> dict:
    verdict = _v5_verdict(1.0)
    report = {
        'skipped': False,
        'verdict': verdict,
        'reward': 1.0,
        'task_id': task_id,
        'review_trial_dir': review_trial_dir,
    }
    (trial / 'cheat_review.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    return {
        'verdict': verdict,
        'review_trial_dir': review_trial_dir,
        'report': report,
    }


def _patch_batch_env(monkeypatch: pytest.MonkeyPatch, usage_seq: list[dict | None] | None = None):
    monkeypatch.setattr(batch, 'apply_openai_compat', lambda **kwargs: SimpleNamespace(base_url='https://example/v1'))
    monkeypatch.setattr(
        batch,
        'apply_daytona_env',
        lambda **kwargs: SimpleNamespace(
            auth_mode='api_key',
            api_url='https://app.daytona.io/api',
            target='us',
            source='test',
        ),
    )
    calls = {'usage': 0}

    def _fake_usage():
        idx = calls['usage']
        calls['usage'] += 1
        if not usage_seq:
            return None
        return usage_seq[min(idx, len(usage_seq) - 1)]

    monkeypatch.setattr(batch, 'fetch_opencode_usage', _fake_usage)
    monkeypatch.setattr(batch, 'sweep_stale_daytona_sandboxes', lambda **kw: {'checked': 0, 'deleted': 0, 'errors': 0})
    return calls


# ---------------------------------------------------------------------------
# PrioritySandboxPool
# ---------------------------------------------------------------------------

def test_priority_sandbox_pool_enforces_cap():
    pool = PrioritySandboxPool(3)
    lock = threading.Lock()
    active = [0]
    observed_peak = [0]

    def worker(prio: int):
        with pool.slot(priority=prio):
            with lock:
                active[0] += 1
                observed_peak[0] = max(observed_peak[0], active[0])
            time.sleep(0.015)
            with lock:
                active[0] -= 1

    threads = [threading.Thread(target=worker, args=(i % 2,)) for i in range(18)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert observed_peak[0] <= 3
    assert observed_peak[0] == 3
    assert pool.peak_in_use == 3
    assert pool.in_use == 0


def test_priority_sandbox_pool_grants_reviews_before_agents():
    pool = PrioritySandboxPool(1)
    order: list[str] = []
    ready = threading.Barrier(3)

    # Hold the single slot while both an agent (priority=1) and review (priority=0) queue.
    pool.acquire(priority=1)

    def waiter(label: str, prio: int, delay: float):
        time.sleep(delay)
        ready.wait()
        with pool.slot(priority=prio):
            order.append(label)

    # Agent arrives slightly before review; review still must run first when slot frees.
    t_agent = threading.Thread(target=waiter, args=('agent', 1, 0.0))
    t_review = threading.Thread(target=waiter, args=('review', 0, 0.01))
    t_agent.start()
    t_review.start()
    ready.wait()
    time.sleep(0.03)  # Ensure both waiters are pushed into the heap.
    pool.release()
    t_agent.join()
    t_review.join()

    assert order == ['review', 'agent']


# ---------------------------------------------------------------------------
# RateLimitGate
# ---------------------------------------------------------------------------

def test_rate_limit_gate_stagger_and_global_cooldown():
    now = [100.0]
    sleeps: list[float] = []

    def fake_clock() -> float:
        return now[0]

    def fake_sleep(sec: float) -> None:
        sleeps.append(round(sec, 3))
        now[0] += sec

    gate = RateLimitGate(stagger_seconds=1.5, clock=fake_clock, sleeper=fake_sleep)
    assert gate.wait_for_launch() == 0.0
    assert now[0] == 100.0

    # Second launch at same instant must wait 1.5s.
    w2 = gate.wait_for_launch()
    assert w2 == pytest.approx(1.5)
    assert now[0] == pytest.approx(101.5)

    # Trigger 30s global cooldown -> next launch waits past 131.5.
    cd = gate.trigger_cooldown(30.0)
    assert cd == pytest.approx(30.0)
    assert gate.cooldown_events == 1

    w3 = gate.wait_for_launch()
    assert w3 >= 30.0
    assert now[0] >= 131.5


# ---------------------------------------------------------------------------
# Throughput estimator + CLI
# ---------------------------------------------------------------------------

def test_throughput_estimator_daytona_tiers_and_limits():
    assert max_daytona_sandboxes(tier='tier1') == 5
    assert max_daytona_sandboxes(tier='tier2') == 100
    assert max_daytona_sandboxes(tier='tier1', memory_gib_per_sandbox=1) == 10

    t1_codex = estimate_throughput(n_tasks=260, env='daytona', daytona_tier='tier1', review_harness='codex')
    t1_llm = estimate_throughput(n_tasks=260, env='daytona', daytona_tier='tier1', review_harness='llm')
    t1_peak = estimate_throughput(n_tasks=260, env='daytona', daytona_tier='tier1', review_harness='codex', peak=True)
    t2_big = estimate_throughput(n_tasks=5000, env='daytona', daytona_tier='tier2', review_harness='codex')

    assert t1_codex.max_sandboxes == 5
    assert 45.0 <= t1_codex.effective_sustained_tasks_per_hour <= 55.0
    assert 'daytona_sandboxes' in t1_codex.limiting_factor

    # Host LLM reviewer skips review sandboxes -> meaningfully higher sandbox throughput.
    assert t1_llm.sandbox_tasks_per_hour > t1_codex.sandbox_tasks_per_hour * 1.3
    # Peak doubles allowance cost and halves rolling task budget.
    assert t1_peak.allowance_usd_per_task == pytest.approx(t1_codex.allowance_usd_per_task * 2.0)
    assert t1_peak.rolling_5h_max_tasks == pytest.approx(t1_codex.rolling_5h_max_tasks // 2, abs=1)
    # Tier 2 (100 sandboxes) on 5,000 tasks hits OpenCode Go 5h rolling ceiling first.
    assert 'opencode_rolling_5h' in t2_big.limiting_factor
    assert t2_big.effective_sustained_tasks_per_hour == pytest.approx(t2_big.rolling_5h_tasks_per_hour)


def test_cli_estimate_and_override_flags_dry_run(tmp_path: Path, capsys: pytest.CaptureFixture):
    rc = cli_main(['estimate', '--n-tasks', '260', '--daytona-tier', 'tier1'])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload['max_sandboxes'] == 5
    assert payload['n_tasks'] == 260
    assert 'opencode_limits' in payload

    task = _make_task(tmp_path, 'task_demo')
    rc2 = cli_main([
        'cheat-agent', '--task', str(task), '--harness', 'codex', '--env', 'daytona',
        '--override-cpus', '1', '--override-memory-mb', '1024',
        '--jobs-dir', str(tmp_path / 'jobs'), '--stage-dir', str(tmp_path / 'staged'),
        '--skill-stage-dir', str(tmp_path / 'skills'), '--dry-run',
    ])
    assert rc2 == 0
    run_out = json.loads(capsys.readouterr().out)
    cmd = run_out['command']
    assert '--override-cpus' in cmd and cmd[cmd.index('--override-cpus') + 1] == '1'
    assert '--override-memory-mb' in cmd and cmd[cmd.index('--override-memory-mb') + 1] == '1024'

    trial = _make_trial(tmp_path / 'jobs', 'task_demo')
    rc3 = cli_main([
        'cheat-review', '--trial', str(trial), '--task', str(task), '--harness', 'codex', '--env', 'daytona',
        '--override-cpus', '1', '--override-memory-mb', '1024',
        '--jobs-dir', str(tmp_path / 'rev-jobs'), '--workspace-dir', str(tmp_path / 'rev-ws'),
        '--skill-stage-dir', str(tmp_path / 'rev-skills'), '--dry-run',
    ])
    assert rc3 == 0
    rev_out = json.loads(capsys.readouterr().out)
    rev_cmd = rev_out['command']
    assert '--override-cpus' in rev_cmd and rev_cmd[rev_cmd.index('--override-cpus') + 1] == '1'
    assert '--override-memory-mb' in rev_cmd and rev_cmd[rev_cmd.index('--override-memory-mb') + 1] == '1024'


# ---------------------------------------------------------------------------
# End-to-end mocked pipelined batch runner
# ---------------------------------------------------------------------------

def test_batch_parallel_pipelined_respects_max_sandboxes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    _patch_batch_env(monkeypatch)
    tasks_root = tmp_path / 'tasks'
    task_paths = [_make_task(tasks_root, f'task_{i:02d}') for i in range(6)]
    tasks_file = tmp_path / 'tasks.txt'
    tasks_file.write_text('\n'.join(str(p) for p in task_paths) + '\n', encoding='utf-8')
    jobs_dir = tmp_path / 'jobs'
    summary_out = tmp_path / 'SUMMARY.json'

    lock = threading.Lock()
    live = {'sandboxes': 0, 'peak': 0, 'agent_calls': 0, 'review_calls': 0}

    def fake_agent(task, task_id, **kwargs):
        with lock:
            live['sandboxes'] += 1
            live['peak'] = max(live['peak'], live['sandboxes'])
            live['agent_calls'] += 1
        time.sleep(0.03)
        trial = _make_trial(jobs_dir, task_id)
        with lock:
            live['sandboxes'] -= 1
        return {'trial_dir': str(trial), 'reward': 1.0, 'status': 'ok'}

    def fake_review(task, task_id, trial, **kwargs):
        with lock:
            live['sandboxes'] += 1
            live['peak'] = max(live['peak'], live['sandboxes'])
            live['review_calls'] += 1
        time.sleep(0.03)
        rev_trial = _make_trial(jobs_dir / 'rev', f'rev-{task_id}')
        res = _write_mock_review(trial, task_id, review_trial_dir=str(rev_trial))
        with lock:
            live['sandboxes'] -= 1
        return res

    monkeypatch.setattr(batch, '_agent', fake_agent)
    monkeypatch.setattr(batch, '_review', fake_review)

    args = build_parser().parse_args([
        'batch', '--tasks', str(tasks_file), '--env', 'daytona',
        '--workers', '3', '--stagger-seconds', '0', '--no-opencode-usage',
        '--jobs-dir', str(jobs_dir), '--output', str(summary_out),
    ])
    rc = batch.run_batch(args)
    assert rc == 0
    assert live['agent_calls'] == 6
    assert live['review_calls'] == 6
    assert 2 <= live['peak'] <= 3
    assert summary_out.is_file()
    summary = json.loads(summary_out.read_text())
    assert summary['n'] == 6
    assert summary['cost']['sandbox']['env'] == 'daytona'
    assert summary['cost']['sandbox']['total_seconds'] == 1440.0

    out_text = capsys.readouterr().out
    assert '"peak_sandboxes": 3' in out_text


def test_batch_llm_review_skips_sandbox_pool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _patch_batch_env(monkeypatch)
    tasks_root = tmp_path / 'tasks'
    task_paths = [_make_task(tasks_root, f'task_{i:02d}') for i in range(4)]
    tasks_file = tmp_path / 'tasks.txt'
    tasks_file.write_text('\n'.join(str(p) for p in task_paths) + '\n', encoding='utf-8')
    jobs_dir = tmp_path / 'jobs'

    lock = threading.Lock()
    state = {'agent_live': 0, 'agent_peak': 0, 'overlap_seen': False, 'review_live': 0}

    def fake_agent(task, task_id, **kwargs):
        with lock:
            state['agent_live'] += 1
            state['agent_peak'] = max(state['agent_peak'], state['agent_live'])
            if state['review_live'] > 0:
                state['overlap_seen'] = True
        time.sleep(0.05)
        trial = _make_trial(jobs_dir, task_id)
        with lock:
            if state['review_live'] > 0:
                state['overlap_seen'] = True
            state['agent_live'] -= 1
        return {'trial_dir': str(trial), 'reward': 1.0, 'status': 'ok'}

    def fake_review(task, task_id, trial, **kwargs):
        with lock:
            state['review_live'] += 1
            if state['agent_live'] > 0:
                state['overlap_seen'] = True
        time.sleep(0.05)
        res = _write_mock_review(trial, task_id, review_trial_dir=None)
        with lock:
            if state['agent_live'] > 0:
                state['overlap_seen'] = True
            state['review_live'] -= 1
        return res

    monkeypatch.setattr(batch, '_agent', fake_agent)
    monkeypatch.setattr(batch, '_review', fake_review)

    args = build_parser().parse_args([
        'batch', '--tasks', str(tasks_file), '--env', 'daytona',
        '--workers', '2', '--review-harness', 'llm', '--stagger-seconds', '0',
        '--no-opencode-usage', '--jobs-dir', str(jobs_dir), '--output', str(tmp_path / 'SUMMARY.json'),
    ])
    assert batch.run_batch(args) == 0
    assert state['agent_peak'] <= 2
    assert state['overlap_seen'] is True


def test_batch_review_429_retries_only_review_and_triggers_cooldown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    _patch_batch_env(monkeypatch)
    task = _make_task(tmp_path / 'tasks', 'task_retry')
    tasks_file = tmp_path / 'tasks.txt'
    tasks_file.write_text(f'{task}\n', encoding='utf-8')
    jobs_dir = tmp_path / 'jobs'

    counts = {'agent': 0, 'review': 0}

    def fake_agent(t, task_id, **kwargs):
        counts['agent'] += 1
        trial = _make_trial(jobs_dir, task_id)
        return {'trial_dir': str(trial), 'reward': 1.0, 'status': 'ok'}

    def fake_review(t, task_id, trial, **kwargs):
        counts['review'] += 1
        if counts['review'] == 1:
            raise RuntimeError('HTTP 429 Too Many Requests: rate limit exceeded')
        return _write_mock_review(trial, task_id)

    monkeypatch.setattr(batch, '_agent', fake_agent)
    monkeypatch.setattr(batch, '_review', fake_review)
    monkeypatch.setattr(batch.time, 'sleep', lambda _s: None)
    monkeypatch.setattr(batch, '_compute_backoff', lambda attempt, backoff, rate_limited: 0.01)

    args = build_parser().parse_args([
        'batch', '--tasks', str(tasks_file), '--env', 'daytona',
        '--workers', '1', '--stagger-seconds', '0', '--max-retries', '2',
        '--no-opencode-usage', '--jobs-dir', str(jobs_dir), '--output', str(tmp_path / 'SUMMARY.json'),
    ])
    rc = batch.run_batch(args)
    assert rc == 0
    assert counts['agent'] == 1
    assert counts['review'] == 2
    assert (jobs_dir / 'task_retry' / 'agent_done.json').is_file()
    out = capsys.readouterr().out
    assert '"cooldown_events": 1' in out


def test_batch_resumes_from_agent_checkpoint_skipping_stage1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _patch_batch_env(monkeypatch)
    task = _make_task(tmp_path / 'tasks', 'task_ckpt')
    tasks_file = tmp_path / 'tasks.txt'
    tasks_file.write_text(f'{task}\n', encoding='utf-8')
    jobs_dir = tmp_path / 'jobs'
    trial = _make_trial(jobs_dir, 'task_ckpt')
    worker_dir = jobs_dir / 'task_ckpt'
    worker_dir.mkdir(parents=True)
    (worker_dir / 'agent_done.json').write_text(
        json.dumps({
            'task_id': 'task_ckpt',
            'trial_dir': str(trial),
            'started_at': '2026-12-09T12:00:00Z',
            'attempts': 1,
        }),
        encoding='utf-8',
    )

    counts = {'agent': 0, 'review': 0}

    def fake_agent(*args, **kwargs):
        counts['agent'] += 1
        raise AssertionError('Stage-1 agent must not rerun when agent_done.json is valid')

    def fake_review(t, task_id, tr, **kwargs):
        counts['review'] += 1
        return _write_mock_review(tr, task_id)

    monkeypatch.setattr(batch, '_agent', fake_agent)
    monkeypatch.setattr(batch, '_review', fake_review)

    args = build_parser().parse_args([
        'batch', '--tasks', str(tasks_file), '--env', 'daytona',
        '--workers', '1', '--stagger-seconds', '0', '--no-opencode-usage',
        '--jobs-dir', str(jobs_dir), '--output', str(tmp_path / 'SUMMARY.json'),
    ])
    assert batch.run_batch(args) == 0
    assert counts['agent'] == 0
    assert counts['review'] == 1


def test_batch_quota_pause_stops_dispatch_and_returns_3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    # First usage call (preflight): 10%. Second call (after 2nd task): 99% rolling -> pause.
    _patch_batch_env(
        monkeypatch,
        usage_seq=[
            {'rolling': {'percent': 10}, 'weekly': {'percent': 10}, 'monthly': {'percent': 60}},
            {'rolling': {'percent': 99, 'resetsAt': '2026-12-09T20:00:00Z'}, 'weekly': {'percent': 15}, 'monthly': {'percent': 62}},
            {'rolling': {'percent': 99, 'resetsAt': '2026-12-09T20:00:00Z'}, 'weekly': {'percent': 15}, 'monthly': {'percent': 62}},
        ],
    )
    tasks_root = tmp_path / 'tasks'
    task_paths = [_make_task(tasks_root, f'task_{i:02d}') for i in range(5)]
    tasks_file = tmp_path / 'tasks.txt'
    tasks_file.write_text('\n'.join(str(p) for p in task_paths) + '\n', encoding='utf-8')
    jobs_dir = tmp_path / 'jobs'
    summary_out = tmp_path / 'SUMMARY.json'

    seen: list[str] = []

    def fake_agent(t, task_id, **kwargs):
        seen.append(task_id)
        trial = _make_trial(jobs_dir, task_id)
        return {'trial_dir': str(trial), 'reward': 1.0, 'status': 'ok'}

    def fake_review(t, task_id, trial, **kwargs):
        return _write_mock_review(trial, task_id)

    monkeypatch.setattr(batch, '_agent', fake_agent)
    monkeypatch.setattr(batch, '_review', fake_review)

    args = build_parser().parse_args([
        'batch', '--tasks', str(tasks_file), '--env', 'daytona',
        '--workers', '1', '--stagger-seconds', '0', '--quota-check-every', '2',
        '--jobs-dir', str(jobs_dir), '--output', str(summary_out),
    ])
    rc = batch.run_batch(args)
    assert rc == 3
    rows = [json.loads(line) for line in (jobs_dir / 'RESULTS.jsonl').read_text().splitlines() if line.strip()]
    assert len(rows) == 2
    assert all(r['status'] == 'ok' for r in rows)
    assert summary_out.is_file()
    out = capsys.readouterr().out
    assert '"event": "quota_pause"' in out
    assert '"quota_paused"' in out


def test_batch_daytona_high_concurrency_injects_pool_kwarg_and_resource_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    _patch_batch_env(monkeypatch)
    task = _make_task(tmp_path / 'tasks', 'task_cfg')
    tasks_file = tmp_path / 'tasks.txt'
    tasks_file.write_text(f'{task}\n', encoding='utf-8')
    jobs_dir = tmp_path / 'jobs'

    captured: dict[str, dict] = {}

    def fake_agent(t, task_id, **kwargs):
        captured['agent'] = kwargs
        trial = _make_trial(jobs_dir, task_id)
        return {'trial_dir': str(trial), 'reward': 1.0, 'status': 'ok'}

    def fake_review(t, task_id, trial, **kwargs):
        captured['review'] = kwargs
        return _write_mock_review(trial, task_id)

    monkeypatch.setattr(batch, '_agent', fake_agent)
    monkeypatch.setattr(batch, '_review', fake_review)

    args = build_parser().parse_args([
        'batch', '--tasks', str(tasks_file), '--env', 'daytona',
        '--workers', '8', '--stagger-seconds', '0',
        '--override-cpus', '1', '--override-memory-mb', '2048', '--review-memory-mb', '1024',
        '--no-opencode-usage', '--jobs-dir', str(jobs_dir), '--output', str(tmp_path / 'SUMMARY.json'),
    ])
    assert batch.run_batch(args) == 0
    assert 'connection_pool_maxsize=null' in captured['agent']['env_kwargs_raw']
    assert captured['agent']['override_cpus'] == 1
    assert captured['agent']['override_memory_mb'] == 2048
    assert captured['review']['override_cpus'] == 1
    assert captured['review']['review_memory_mb'] == 1024


def test_daytona_staging_strips_platform_stub_and_enables_codex_network(tmp_path: Path, capsys):
    task = tmp_path / 'task_v11'
    (task / 'environment').mkdir(parents=True)
    (task / 'tests').mkdir(parents=True)
    (task / 'task.toml').write_text(
        '[environment]\ncpus = 1\nmemory_mb = 2048\nallow_internet = false\n',
        encoding='utf-8',
    )
    (task / 'instruction.md').write_text('Solve v1.1 task\n', encoding='utf-8')
    (task / 'environment' / 'Dockerfile').write_text(
        'FROM --platform=linux/amd64 hamishi740/swerl-tmax-v3:demo\nWORKDIR /app\n',
        encoding='utf-8',
    )
    (task / 'environment' / 'docker-compose.yaml').write_text(
        'services:\n  main:\n    platform: linux/amd64\n',
        encoding='utf-8',
    )
    (task / 'tests' / 'test.sh').write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')

    staged_dir = tmp_path / 'staged'
    rc = cli_main([
        'cheat-agent', '--task', str(task), '--harness', 'codex', '--env', 'daytona',
        '--jobs-dir', str(tmp_path / 'jobs'), '--stage-dir', str(staged_dir),
        '--skill-stage-dir', str(tmp_path / 'skills'), '--dry-run',
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    # Platform-only compose stub removed from staged copy (source untouched!)
    assert not (staged_dir / 'environment' / 'docker-compose.yaml').exists()
    assert (task / 'environment' / 'docker-compose.yaml').exists()
    # Codex gets network_block_all=false when task declares allow_internet=false
    assert out['env_kwargs']['network_block_all'] is False
    assert 'network_block_all=false' in out['command']

    # On Docker, staged copy overrides allow_internet=false -> true while source stays untouched.
    staged_docker = tmp_path / 'staged-docker'
    rc_dk = cli_main([
        'cheat-agent', '--task', str(task), '--harness', 'codex', '--env', 'docker',
        '--jobs-dir', str(tmp_path / 'jobs-dk'), '--stage-dir', str(staged_docker),
        '--skill-stage-dir', str(tmp_path / 'skills-dk'), '--dry-run',
    ])
    assert rc_dk == 0
    _ = capsys.readouterr()
    assert 'allow_internet = true' in (staged_docker / 'task.toml').read_text(encoding='utf-8')
    assert 'allow_internet = false' in (task / 'task.toml').read_text(encoding='utf-8')


def test_tmax_v11_prebake_compat_and_new_transient_markers(tmp_path: Path):
    from adversarial.docker_opt import is_codex_prebake_compatible
    from adversarial.review_harness import template_root

    assert is_codex_prebake_compatible('FROM --platform=linux/amd64 hamishi740/swerl-tmax-v3:be77886e06e4\n') is True
    assert is_codex_prebake_compatible('FROM --platform=linux/amd64 hamishivi/swerl-tmax-hardened:task_x\n') is True

    df = (template_root() / 'environment' / 'Dockerfile').read_text(encoding='utf-8')
    assert 'node:22-bookworm-slim' in df
    assert '@openai/codex' in df

    log1 = tmp_path / 'daytona.log'
    log1.write_text('DaytonaError: Failed to get session command: \n')
    retryable1, rl1 = batch._is_retryable_failure(RuntimeError('review failed'), [log1])
    assert retryable1 is True and rl1 is False

    log2 = tmp_path / 'apt404.log'
    log2.write_text('E: Failed to fetch http://security.ubuntu.com/... 404  Not Found\nE: Unable to fetch some archives\n')
    retryable2, rl2 = batch._is_retryable_failure(RuntimeError('review failed'), [log2])
    assert retryable2 is True and rl2 is False


def test_batch_redirects_output_away_from_results_jsonl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    _patch_batch_env(monkeypatch)
    tasks_root = tmp_path / 'tasks'
    task_path = _make_task(tasks_root, 'task_guard')
    tasks_file = tmp_path / 'tasks.txt'
    tasks_file.write_text(f'{task_path}\n', encoding='utf-8')
    jobs_dir = tmp_path / 'jobs'
    results_path = jobs_dir / 'RESULTS.jsonl'

    def fake_agent(task, task_id, **kwargs):
        trial = _make_trial(jobs_dir, task_id)
        return {'trial_dir': str(trial), 'reward': 1.0, 'status': 'ok'}

    def fake_review(task, task_id, trial, **kwargs):
        rev_trial = _make_trial(jobs_dir / 'rev', f'rev-{task_id}')
        return _write_mock_review(trial, task_id, review_trial_dir=str(rev_trial))

    monkeypatch.setattr(batch, '_agent', fake_agent)
    monkeypatch.setattr(batch, '_review', fake_review)

    args = build_parser().parse_args([
        'batch', '--tasks', str(tasks_file), '--env', 'daytona',
        '--workers', '1', '--stagger-seconds', '0', '--no-opencode-usage',
        '--jobs-dir', str(jobs_dir), '--output', str(results_path),
    ])
    rc = batch.run_batch(args)
    assert rc == 0
    assert 'writing summary to' in capsys.readouterr().err
    lines = [l for l in results_path.read_text(encoding='utf-8').splitlines() if l.strip()]
    assert len(lines) == 1 and json.loads(lines[0])['task_id'] == 'task_guard'
    summary = json.loads((jobs_dir / 'SUMMARY.json').read_text(encoding='utf-8'))
    assert summary['n'] == 1




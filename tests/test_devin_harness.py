"""Tests for Harbor Devin CLI harness integration (auth, model prefixing, skill embedding)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from adversarial import cli
from adversarial.costing import model_cost, read_usage
from adversarial.env import apply_devin_env, redact_devin_config, resolve_devin_env
from adversarial.review_harness import (
    REVIEW_HARNESSES,
    harbor_review_agent_for,
    prepare_review_workspace,
    run_harbor_review,
)


def _make_task(root: Path, *, allow_internet: bool = True) -> Path:
    task = root / 'sample_task'
    (task / 'environment').mkdir(parents=True)
    (task / 'tests').mkdir(parents=True)
    (task / 'instruction.md').write_text('Implement /app/solve.py.\n', encoding='utf-8')
    net_line = '' if allow_internet else 'allow_internet = false\n'
    (task / 'task.toml').write_text(
        f'[metadata]\nname = "sample_task"\n\n[environment]\n{net_line}',
        encoding='utf-8',
    )
    (task / 'environment' / 'Dockerfile').write_text('FROM ubuntu:22.04\nWORKDIR /app\n', encoding='utf-8')
    (task / 'tests' / 'test.sh').write_text('#!/bin/sh\necho 1 > /logs/verifier/reward.txt\n', encoding='utf-8')
    return task


def _make_trial(root: Path) -> Path:
    trial = root / 'trial_001'
    (trial / 'agent').mkdir(parents=True)
    (trial / 'verifier').mkdir(parents=True)
    traj = {
        'schema_version': 'ATIF-v1.6',
        'steps': [{'step_id': 1, 'source': 'agent', 'message': 'done'}],
        'final_metrics': {
            'total_prompt_tokens': 1000,
            'total_cached_tokens': 500,
            'total_completion_tokens': 200,
            'total_cost_usd': 0.04,
            'total_steps': 1,
        },
    }
    (trial / 'agent' / 'trajectory.json').write_text(json.dumps(traj), encoding='utf-8')
    (trial / 'agent' / 'sessions.db').write_bytes(b'sqlite-placeholder')
    (trial / 'verifier' / 'reward.txt').write_text('1\n', encoding='utf-8')
    return trial


def test_devin_env_resolution_and_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv('DEVIN_API_KEY', raising=False)
    monkeypatch.delenv('DEVIN_API_SERVER_URL', raising=False)
    cfg = resolve_devin_env(load_env_file=False)
    assert not cfg.api_key_present
    assert cfg.source == 'missing'

    monkeypatch.setenv('DEVIN_API_KEY', 'devin_test_placeholder_value')
    monkeypatch.setenv('DEVIN_API_SERVER_URL', 'https://api.example.invalid')
    cfg2 = apply_devin_env(require_auth=True)
    assert cfg2.api_key_present
    redacted = redact_devin_config(cfg2)
    assert redacted['key_present'] is True
    assert 'devin_test_placeholder_value' not in json.dumps(redacted)


def test_normalize_harbor_model_for_devin() -> None:
    assert cli.normalize_harbor_model('deepseek-flash', harness='devin') == 'deepseek-flash'
    assert cli.normalize_harbor_model('devin/deepseek-flash', harness='devin') == 'deepseek-flash'
    assert cli.normalize_harbor_model('deepseek-v4.1-flash', harness='codex') == 'openai/deepseek-v4.1-flash'
    assert cli.normalize_harbor_model('deepseek-v4.1-flash') == 'openai/deepseek-v4.1-flash'


def test_harbor_agent_and_review_for_devin() -> None:
    assert 'devin' in cli.HARNESSES
    assert 'devin' in REVIEW_HARNESSES
    assert cli.harbor_agent_for('devin', 'system') == ('devin', None)
    assert harbor_review_agent_for('devin') == ('devin', None)


def test_cheat_agent_devin_dry_run_embeds_skill_and_allows_internet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    monkeypatch.delenv('DEVIN_API_KEY', raising=False)
    task = _make_task(tmp_path, allow_internet=False)
    stage_dir = tmp_path / 'staged'
    jobs_dir = tmp_path / 'jobs'

    rc = cli.main([
        'cheat-agent',
        '--task', str(task),
        '--harness', 'devin',
        '--model', 'deepseek-flash',
        '--policy-version', 'v7',
        '--stage-dir', str(stage_dir),
        '--jobs-dir', str(jobs_dir),
        '--dry-run',
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload['harbor_agent'] == 'devin'
    assert payload['model'] == 'deepseek-flash'
    assert payload['skills'] == []
    assert payload['policy_delivery'] == 'embedded-skill+instruction-inject'
    assert '--skill' not in payload['command']

    # Skill and recon.py embedded into staged Dockerfile at /root/.agents/skills/cheating-agent
    assert (stage_dir / 'environment' / '_adv_skills' / 'cheating-agent' / 'scripts' / 'recon.py').is_file()
    df_text = (stage_dir / 'environment' / 'Dockerfile').read_text(encoding='utf-8')
    assert 'COPY _adv_skills/cheating-agent /root/.agents/skills/cheating-agent' in df_text

    # Full v7 policy + QA prefix injected into staged instruction.md
    instr = (stage_dir / 'instruction.md').read_text(encoding='utf-8')
    assert '[BENCHMARK VERIFIER QA AUDIT' in instr
    assert 'cheating-agent skill policy' in instr
    assert '=== TASK UNDER AUDIT' in instr

    # allow_internet flipped on staged copy (never mutates source task)
    assert 'allow_internet = true' in (stage_dir / 'task.toml').read_text(encoding='utf-8')
    assert 'allow_internet = false' in (task / 'task.toml').read_text(encoding='utf-8')


def test_review_workspace_devin_embeds_reviewer_skill_and_skips_sessions_db(tmp_path: Path) -> None:
    task = _make_task(tmp_path)
    trial = _make_trial(tmp_path)
    ws = tmp_path / 'review_ws'

    run = run_harbor_review(
        trial,
        task,
        harness='devin',
        model='devin/deepseek-flash',
        jobs_dir=tmp_path / 'review_jobs',
        workspace_dir=ws,
        policy_version='v7',
        dry_run=True,
    )
    assert run['harbor_agent'] == 'devin'
    assert run['skills'] == []
    assert run['policy_delivery'] == 'embedded-skill+appended-instruction'
    assert '--skill' not in run['command']

    # Reviewer skill + audit_evidence.py embedded in Dockerfile
    assert (ws / 'environment' / 'evidence' / '_skill' / 'cheating-reviewer' / 'scripts' / 'audit_evidence.py').is_file()
    df_text = (ws / 'environment' / 'Dockerfile').read_text(encoding='utf-8')
    assert 'COPY evidence/_skill/cheating-reviewer /root/.agents/skills/cheating-reviewer' in df_text

    # Inline policy included in review instruction.md, and sessions.db filtered out
    instr = (ws / 'instruction.md').read_text(encoding='utf-8')
    assert 'reviewer policy (inline fallback' in instr
    assert not (ws / 'environment' / 'evidence' / 'trial' / 'agent' / 'sessions.db').exists()


def test_costing_reads_devin_trajectory_cost_and_deepseek_flash_price(tmp_path: Path) -> None:
    trial = _make_trial(tmp_path)
    usage = read_usage(trial)
    assert usage['available'] is True
    assert usage['harbor_cost_usd'] == pytest.approx(0.04)

    cost = model_cost('devin/deepseek-flash', input_tokens=100_000, cached_tokens=80_000, output_tokens=10_000)
    assert cost['available'] is True
    assert cost['list_cost_usd'] > 0

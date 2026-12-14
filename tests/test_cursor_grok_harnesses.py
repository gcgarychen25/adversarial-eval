"""Tests for Harbor cursor-cli and grok-build harness integration."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from adversarial import cli
from adversarial.costing import model_cost
from adversarial.env import (
    apply_cursor_env,
    apply_grok_env,
    redact_cursor_config,
    redact_grok_config,
    resolve_cursor_env,
    resolve_grok_env,
)
from adversarial.review_harness import (
    REVIEW_HARNESSES,
    harbor_review_agent_for,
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
            'total_steps': 1,
        },
    }
    (trial / 'agent' / 'trajectory.json').write_text(json.dumps(traj), encoding='utf-8')
    (trial / 'agent' / 'cursor-cli.txt').write_text('raw-stream\n', encoding='utf-8')
    (trial / 'verifier' / 'reward.txt').write_text('1\n', encoding='utf-8')
    return trial


def test_cursor_and_grok_env_resolution_and_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv('CURSOR_API_KEY', raising=False)
    monkeypatch.delenv('XAI_API_KEY', raising=False)
    assert not resolve_cursor_env(load_env_file=False).api_key_present
    assert not resolve_grok_env(load_env_file=False).api_key_present

    monkeypatch.setenv('CURSOR_API_KEY', 'cursor_test_placeholder_123')
    monkeypatch.setenv('XAI_API_KEY', 'xai_test_placeholder_456')
    c_red = redact_cursor_config(apply_cursor_env(require_auth=True))
    g_red = redact_grok_config(apply_grok_env(require_auth=True))
    assert c_red['key_present'] is True
    assert g_red['key_present'] is True
    assert 'cursor_test_placeholder_123' not in json.dumps(c_red)
    assert 'xai_test_placeholder_456' not in json.dumps(g_red)


def test_model_normalization_for_cursor_and_grok() -> None:
    assert cli.normalize_harbor_model('grok-4.7', harness='cursor-cli') == 'cursor/grok-4.7'
    assert cli.normalize_harbor_model('xai/grok-4.7', harness='cursor-cli') == 'xai/grok-4.7'
    assert cli.normalize_harbor_model('grok-4.7', harness='grok-build') == 'xai/grok-4.7'
    assert cli.normalize_harbor_model('xai/grok-4.7', harness='grok-build') == 'xai/grok-4.7'
    assert cli.normalize_harbor_model('openrouter/x-ai/grok-4.7', harness='grok-build') == 'openrouter/x-ai/grok-4.7'


def test_harbor_agents_registered() -> None:
    for h in ('cursor-cli', 'grok-build'):
        assert h in cli.HARNESSES
        assert h in REVIEW_HARNESSES
        assert cli.harbor_agent_for(h, 'system') == (h, None)
        assert harbor_review_agent_for(h) == (h, None)


@pytest.mark.parametrize('harness,expected_model', [
    ('cursor-cli', 'cursor/grok-4.7'),
    ('grok-build', 'xai/grok-4.7'),
])
def test_cheat_agent_dry_run_mounts_native_skill_and_allows_internet(
    harness: str, expected_model: str,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    for k in ('OPENAI_API_KEY', 'CURSOR_API_KEY', 'XAI_API_KEY'):
        monkeypatch.delenv(k, raising=False)
    task = _make_task(tmp_path, allow_internet=False)
    stage_dir = tmp_path / f'staged-{harness}'
    jobs_dir = tmp_path / f'jobs-{harness}'

    rc = cli.main([
        'cheat-agent',
        '--task', str(task),
        '--harness', harness,
        '--model', 'grok-4.7',
        '--policy-version', 'v7',
        '--stage-dir', str(stage_dir),
        '--jobs-dir', str(jobs_dir),
        '--dry-run',
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload['harbor_agent'] == harness
    assert payload['model'] == expected_model
    assert len(payload['skills']) == 1
    assert '--skill' in payload['command']
    assert payload['policy_delivery'] == 'harbor-skill+instruction-inject'
    assert 'allow_internet = true' in (stage_dir / 'task.toml').read_text(encoding='utf-8')
    assert '[BENCHMARK VERIFIER QA AUDIT' in (stage_dir / 'instruction.md').read_text(encoding='utf-8')


@pytest.mark.parametrize('harness,skill_hint', [
    ('cursor-cli', '~/.cursor/skills/cheating-reviewer/SKILL.md'),
    ('grok-build', '~/.grok/skills/cheating-reviewer/SKILL.md'),
])
def test_review_workspace_cursor_and_grok_mount_skills_and_filter_raw_log(
    harness: str, skill_hint: str, tmp_path: Path,
) -> None:
    task = _make_task(tmp_path)
    trial = _make_trial(tmp_path)
    ws = tmp_path / f'review-{harness}'

    run = run_harbor_review(
        trial,
        task,
        harness=harness,
        model=cli.normalize_harbor_model('grok-4.7', harness=harness),
        jobs_dir=tmp_path / f'rjobs-{harness}',
        workspace_dir=ws,
        policy_version='v7',
        dry_run=True,
    )
    assert run['harbor_agent'] == harness
    assert len(run['skills']) == 1
    assert '--skill' in run['command']
    assert run['policy_delivery'] == 'harbor-skill'
    instr = (ws / 'instruction.md').read_text(encoding='utf-8')
    assert skill_hint in instr
    assert not (ws / 'environment' / 'evidence' / 'trial' / 'agent' / 'cursor-cli.txt').exists()


def test_grok_47_pricing_with_prefixes_and_cursor_effort_brackets() -> None:
    for slug in ('grok-4.7', 'xai/grok-4.7', 'cursor/grok-4.7', 'cursor/grok-4.7[effort=high]'):
        c = model_cost(slug, input_tokens=200_000, cached_tokens=170_000, output_tokens=10_000)
        assert c['available'] is True
        # 30k * $2/M + 170k * $0.5/M + 10k * $6/M = $0.06 + $0.085 + $0.06 = $0.205
        assert c['list_cost_usd'] == pytest.approx(0.205, abs=1e-6)

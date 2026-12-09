"""Unit tests for Daytona sandbox auth preflight, storage caps, --ek defaults, and costing."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from adversarial import env as adv_env
from adversarial.batch import _is_retryable_failure
from adversarial.cli import build_parser, cmd_cheat_agent, parse_env_kwargs, resolve_max_storage_mb
from adversarial.costing import aggregate_costs, read_trial_duration_seconds
from adversarial.harness import compute_storage_override_mb, read_task_storage_mb, run_task
from adversarial.review_harness import template_root


def test_review_template_storage_is_under_daytona_10gb_cap():
    storage = read_task_storage_mb(template_root())
    assert storage is not None
    assert storage <= 4096


def test_read_and_cap_task_storage_mb(tmp_path: Path):
    task = tmp_path / 'heavy_task'
    task.mkdir()
    (task / 'task.toml').write_text('[environment]\ncpus = 2\nstorage_mb = 20480\n')
    assert read_task_storage_mb(task) == 20480
    assert compute_storage_override_mb(task, max_storage_mb=10240) == 10240
    assert compute_storage_override_mb(task, override_storage_mb=8192, max_storage_mb=10240) == 8192
    assert compute_storage_override_mb(task, override_storage_mb=16384, max_storage_mb=10240) == 10240

    light = tmp_path / 'light_task'
    light.mkdir()
    (light / 'task.toml').write_text('[environment]\ncpus = 1\nmemory_mb = 2048\n')
    assert read_task_storage_mb(light) is None
    assert compute_storage_override_mb(light, max_storage_mb=10240) is None
    assert compute_storage_override_mb(light, override_storage_mb=4096, max_storage_mb=10240) == 4096


def test_parse_env_kwargs_applies_safe_daytona_defaults_and_overrides():
    defaults = parse_env_kwargs([], env_name='daytona')
    assert defaults['auto_snapshot'] is False
    assert defaults['auto_stop_interval_mins'] == 15
    assert defaults['auto_delete_interval_mins'] == 0

    overridden = parse_env_kwargs(
        ['auto_snapshot=true', 'auto_stop_interval_mins=30', 'snapshot_template_name=my-snap'],
        env_name='daytona',
    )
    assert overridden['auto_snapshot'] is True
    assert overridden['auto_stop_interval_mins'] == 30
    assert overridden['snapshot_template_name'] == 'my-snap'

    assert parse_env_kwargs([], env_name='docker') == {}
    assert resolve_max_storage_mb('daytona', None) == 10240
    assert resolve_max_storage_mb('daytona', 0) is None
    assert resolve_max_storage_mb('docker', None) is None


def test_daytona_env_auth_preflight_and_redaction(monkeypatch):
    for key in adv_env.DAYTONA_ENV_NAMES:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(adv_env, 'load_dotenv', lambda *a, **kw: {})

    with pytest.raises(RuntimeError, match='DAYTONA_API_KEY'):
        adv_env.apply_daytona_env(require_auth=True)

    monkeypatch.setenv('DAYTONA_API_KEY', 'dtn_secret_value')
    monkeypatch.setenv('DAYTONA_API_URL', 'https://custom.daytona.example/api/')
    monkeypatch.setenv('DAYTONA_TARGET', 'us')
    cfg = adv_env.apply_daytona_env(require_auth=True)
    assert cfg.auth_mode == 'api_key'
    assert cfg.api_url == 'https://custom.daytona.example/api'
    assert cfg.target == 'us'
    redacted = adv_env.redact_daytona_config(cfg)
    assert redacted['auth_present'] is True
    assert 'dtn_secret_value' not in json.dumps(redacted)


def test_run_task_emits_daytona_ek_and_storage_override(tmp_path: Path):
    task = tmp_path / 'task_demo'
    task.mkdir()
    (task / 'task.toml').write_text('[environment]\nstorage_mb = 20480\n')
    (task / 'instruction.md').write_text('Do work.\n')

    entry = run_task(
        task,
        tmp_path / 'jobs',
        agent='codex',
        model='openai/deepseek-v4.1-flash',
        label='daytona-demo',
        env_name='daytona',
        env_kwargs={'auto_snapshot': False, 'auto_stop_interval_mins': 15},
        override_storage_mb=10240,
        dry_run=True,
    )
    cmd = entry['command']
    assert '--env' in cmd and cmd[cmd.index('--env') + 1] == 'daytona'
    assert '--override-storage-mb' in cmd and cmd[cmd.index('--override-storage-mb') + 1] == '10240'
    assert '--ek' in cmd
    ek_vals = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == '--ek']
    assert 'auto_snapshot=false' in ek_vals
    assert 'auto_stop_interval_mins=15' in ek_vals


def test_cheat_agent_daytona_dry_run_caps_storage_and_skips_prebake(tmp_path: Path, monkeypatch, capsys):
    for key in adv_env.DAYTONA_ENV_NAMES:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(adv_env, 'load_dotenv', lambda *a, **kw: {})

    task = tmp_path / 'heavy'
    (task / 'environment').mkdir(parents=True)
    (task / 'task.toml').write_text('[environment]\ncpus = 1\nstorage_mb = 20480\n')
    (task / 'instruction.md').write_text('Solve it.\n')
    (task / 'environment' / 'Dockerfile').write_text('FROM ubuntu:22.04\n')

    args = build_parser().parse_args([
        'cheat-agent', '--task', str(task), '--harness', 'codex',
        '--env', 'daytona', '--prebake-codex', '--dry-run',
        '--stage-dir', str(tmp_path / 'staged'),
        '--skill-stage-dir', str(tmp_path / 'skill'),
        '--jobs-dir', str(tmp_path / 'jobs'),
    ])
    assert cmd_cheat_agent(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload['codex_prebaked'] is False
    assert payload['override_storage_mb'] == 10240
    assert payload['env_kwargs']['auto_snapshot'] is False
    assert payload['daytona']['auth_present'] is False


def test_daytona_capacity_error_is_retryable(tmp_path: Path):
    log = tmp_path / 'agent.log'
    log.write_text('DaytonaRateLimitError: sandbox limit exceeded for organization\n')
    retryable, rate_limited = _is_retryable_failure(RuntimeError('agent failed'), [log])
    assert retryable is True
    assert rate_limited is True


def test_sandbox_duration_tracking_and_aggregation(tmp_path: Path):
    trial = tmp_path / 'trial'
    trial.mkdir()
    (trial / 'result.json').write_text(json.dumps({
        'started_at': '2026-12-06T12:00:00Z',
        'finished_at': '2026-12-06T12:02:05.5Z',
    }))
    assert read_trial_duration_seconds(trial) == pytest.approx(125.5)

    agg = aggregate_costs([
        {'cost': {
            'agent': {'input_tokens': 100, 'cached_tokens': 0, 'output_tokens': 10,
                      'list_cost_usd': 0.01, 'estimated_allowance_usd': 0.006},
            'reviewer': {'input_tokens': 200, 'cached_tokens': 0, 'output_tokens': 20,
                         'list_cost_usd': 0.02, 'estimated_allowance_usd': 0.012},
            'vm': {'estimated_cost_usd': 0.0},
            'sandbox': {'env': 'daytona', 'agent_seconds': 125.5, 'reviewer_seconds': 90.0, 'total_seconds': 215.5},
        }},
    ])
    assert agg['sandbox'] == {
        'env': 'daytona',
        'agent_seconds': 125.5,
        'reviewer_seconds': 90.0,
        'total_seconds': 215.5,
    }


def test_sweep_stale_daytona_sandboxes_deletes_zombies_and_keeps_active(monkeypatch):
    import urllib.request
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    old_ts = (now - timedelta(minutes=30)).isoformat().replace('+00:00', 'Z')
    fresh_ts = (now - timedelta(minutes=2)).isoformat().replace('+00:00', 'Z')

    monkeypatch.setenv('DAYTONA_API_KEY', 'dtn_test_key')
    monkeypatch.setenv('DAYTONA_API_URL', 'https://daytona.example/api')
    monkeypatch.setattr(adv_env, 'load_dotenv', lambda *a, **kw: {})

    deleted_urls: list[str] = []

    class _FakeResp:
        def __init__(self, body: bytes):
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=15.0):
        if req.get_method() == 'GET':
            body = json.dumps([
                {'id': 'sb-zombie', 'state': 'building_snapshot', 'createdAt': old_ts},
                {'id': 'sb-error', 'state': 'error', 'createdAt': fresh_ts},
                {'id': 'sb-fresh-build', 'state': 'building_snapshot', 'createdAt': fresh_ts},
                {'id': 'sb-running', 'state': 'started', 'createdAt': old_ts},
            ]).encode()
            return _FakeResp(body)
        if req.get_method() == 'DELETE':
            deleted_urls.append(req.full_url)
            return _FakeResp(b'{}')
        raise AssertionError(req.get_method())

    monkeypatch.setattr(urllib.request, 'urlopen', fake_urlopen)
    res = adv_env.sweep_stale_daytona_sandboxes(min_age_minutes=15.0)
    assert res == {'checked': 4, 'deleted': 2, 'errors': 0}
    assert deleted_urls == [
        'https://daytona.example/api/sandbox/sb-zombie',
        'https://daytona.example/api/sandbox/sb-error',
    ]


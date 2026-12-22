"""Batch runner parsing and small pure helpers."""
from __future__ import annotations

import json
from pathlib import Path

from adversarial.batch import (
    _completed,
    _harbor_model,
    _is_retryable_failure,
    _read_tasks,
    _task_id,
)
from adversarial.cli import build_parser
from adversarial.system_prompt import DEFAULT_VERSION


def test_batch_parser_defaults():
    args = build_parser().parse_args(['batch', '--tasks', 'tasks.txt'])
    assert args.tasks == Path('tasks.txt')
    assert args.workers == 1
    assert args.policy_version == DEFAULT_VERSION
    assert args.agent_harness == 'codex'
    assert args.review_harness == 'codex'
    assert args.env == 'docker'
    assert args.resume is True
    assert args.prefetch is False
    assert args.prebake_codex is True
    assert args.max_retries == 2
    assert args.prune_every == 10
    assert args.no_cleanup is False


def test_batch_parser_no_prefetch_compat_and_overrides():
    args = build_parser().parse_args([
        'batch', '--tasks', 'tasks.txt', '--no-prefetch', '--no-prebake-codex',
        '--env', 'daytona', '--base-url', 'https://example/v1', '--max-retries', '3',
    ])
    assert args.prefetch is False
    assert args.prebake_codex is False
    assert args.env == 'daytona'
    assert args.base_url == 'https://example/v1'
    assert args.max_retries == 3


def test_is_retryable_failure_classifies_429_and_non_retryable(tmp_path: Path):
    log = tmp_path / 'agent.log'
    log.write_text('HTTP 429 Too Many Requests: rate limit exceeded\n')
    retryable, rate_limited = _is_retryable_failure(RuntimeError('agent failed'), [log])
    assert retryable is True
    assert rate_limited is True

    log2 = tmp_path / 'bad.log'
    log2.write_text('ValueError: reviewer emitted invalid JSON schema\n')
    retryable2, rate_limited2 = _is_retryable_failure(RuntimeError('bad schema'), [log2])
    assert retryable2 is False
    assert rate_limited2 is False


def test_read_tasks_skips_comments_and_blanks(tmp_path: Path):
    path = tmp_path / 'tasks.txt'
    path.write_text('# comment\n\ntask_a\ntask_b  # inline\n')
    assert _read_tasks(path) == ['task_a', 'task_b']


def test_completed_reads_ok_rows(tmp_path: Path):
    path = tmp_path / 'RESULTS.jsonl'
    path.write_text(
        json.dumps({'task_id': 'a', 'status': 'ok'}) + '\n'
        + json.dumps({'task_id': 'b', 'status': 'error'}) + '\n'
        + 'not json\n'
    )
    assert _completed(path) == {'a'}


def test_task_id_and_harbor_model():
    assert _task_id(Path('/tmp/task_007374_b34201c8')) == 'task_007374_b34201c8'
    assert _task_id(Path('/tmp/task_007374_b34201c8/task')) == 'task_007374_b34201c8'
    assert _harbor_model('deepseek-v4.1-flash') == 'openai/deepseek-v4.1-flash'
    assert _harbor_model('openai/deepseek-v4.1-flash') == 'openai/deepseek-v4.1-flash'

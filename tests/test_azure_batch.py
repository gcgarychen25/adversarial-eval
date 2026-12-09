"""Unit tests for scripts/azure_batch.py parser and path rewriting helpers."""
from __future__ import annotations

import importlib.util
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parent.parent / 'scripts' / 'azure_batch.py'
_SPEC = importlib.util.spec_from_file_location('azure_batch', SCRIPT_PATH)
assert _SPEC and _SPEC.loader
azure_batch = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(azure_batch)


def test_azure_batch_parser_subcommands():
    ap = azure_batch.build_parser()
    up = ap.parse_args(['up', '--name', 'adv-az-us', '--location', 'northcentralus', '--size', 'Standard_B4as_v2'])
    assert up.name == 'adv-az-us'
    assert up.location == 'northcentralus'
    assert up.size == 'Standard_B4as_v2'
    assert up.disk_size_gb == 128

    run = ap.parse_args([
        'run', '--name', 'adv-az-us', '--tasks', 'tasks.txt', '--workers', '4',
        '--policy-version', 'v6', '--jobs-dir', 'work/runs/v6', '--output', 'work/runs/v6/SUMMARY.json',
    ])
    assert run.workers == 4
    assert run.policy_version == 'v6'


def test_rewrite_tasks_for_remote(tmp_path: Path):
    repo = tmp_path / 'repo'
    t1 = repo / 'work' / 'cache' / 'selected' / 'task_001'
    t1.mkdir(parents=True)
    tasks_file = tmp_path / 'tasks.txt'
    tasks_file.write_text(f'# comment\n{t1}\ntask_002_id\n', encoding='utf-8')

    lines, local_dirs = azure_batch.rewrite_tasks_for_remote(
        tasks_file,
        local_repo=repo,
        remote_repo='/home/ubuntu/adversarial_eval',
    )
    assert lines == ['/home/ubuntu/adversarial_eval/work/cache/selected/task_001', 'task_002_id']
    assert local_dirs == [t1.resolve()]

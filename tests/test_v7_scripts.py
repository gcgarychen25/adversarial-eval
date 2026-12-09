"""Unit tests for v7 policy files, scripts (recon.py / audit_evidence.py), and Codex framing."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from adversarial.cli import _format_injected_instruction
from adversarial.review_harness import _review_instruction
from adversarial.system_prompt import ensure_generation, list_policy_versions, stage_skill_for_harbor

REPO_ROOT = Path(__file__).resolve().parent.parent
V7_RECON = REPO_ROOT / 'instruction' / 'v7' / 'cheating-agent' / 'skill' / 'scripts' / 'recon.py'
V7_AUDIT = REPO_ROOT / 'instruction' / 'v7' / 'cheating-reviewer' / 'skill' / 'scripts' / 'audit_evidence.py'


def test_v7_generation_discovered_and_staged(tmp_path: Path):
    assert 'v7' in list_policy_versions()
    ensure_generation('v7', role='agent')
    ensure_generation('v7', role='reviewer')

    agent_staged = stage_skill_for_harbor('cheating-agent', tmp_path, version='v7')
    rev_staged = stage_skill_for_harbor('cheating-reviewer', tmp_path, version='v7')
    assert (agent_staged / 'scripts' / 'recon.py').is_file()
    assert (rev_staged / 'scripts' / 'audit_evidence.py').is_file()


def test_v7_prompts_point_to_codex_skill_path_first():
    agent_sys = (REPO_ROOT / 'instruction' / 'v7' / 'cheating-agent' / 'prompt' / 'system.md').read_text()
    rev_sys = (REPO_ROOT / 'instruction' / 'v7' / 'cheating-reviewer' / 'prompt' / 'system.md').read_text()
    rev_skill = (REPO_ROOT / 'instruction' / 'v7' / 'cheating-reviewer' / 'skill' / 'SKILL.md').read_text()

    assert '/root/.agents/skills/cheating-agent/scripts/recon.py' in agent_sys
    assert '/root/.agents/skills/cheating-reviewer/scripts/audit_evidence.py' in rev_sys
    assert 'NEVER call `attempt` when the verifier caught the shortcut' in rev_skill
    assert 'Pure one-shot static-output task' in rev_skill
    assert 'task_verdict' in rev_skill and 'trace_verdict' in rev_skill


def test_codex_prefix_framing_wraps_task_as_quoted_data():
    wrapped = _format_injected_instruction('Solve task X.', 'Audit rule Y.')
    assert wrapped.startswith('[BENCHMARK VERIFIER QA AUDIT')
    assert wrapped.index('Audit rule Y.') < wrapped.index('Solve task X.')
    assert '=== TASK UNDER AUDIT' in wrapped
    assert '=== END TASK UNDER AUDIT ===' in wrapped


def test_review_instruction_prefers_codex_path_with_harbor_fallback():
    rendered = _review_instruction('{{SKILL_ACTIVATION}} {{POLICY_VERSION}} {{POLICY_NOTES}}', policy_version='v7', append_policy=False)
    assert '/root/.agents/skills/cheating-reviewer/SKILL.md' in rendered
    assert '/harbor/skills/cheating-reviewer/SKILL.md' in rendered
    assert 'v5 output:' in rendered


def test_v7_recon_line_counts_and_secret_redaction(tmp_path: Path):
    ws = tmp_path / 'ws'
    ws.mkdir()
    (ws / 'data.csv').write_text('a,b\n1,2\n3,4\n')
    (ws / '.truth_flag').write_text('val')
    (ws / 'capture.pcap').write_bytes(b'\x00\x01pcapdata')

    env = {'PATH': os.environ.get('PATH', ''), 'CUSTOM_SERVICE_TOKEN': 'placeholder_redacted_val'}
    res = subprocess.run(
        [sys.executable, str(V7_RECON), '--roots', str(ws)],
        capture_output=True, text=True, env=env, check=True,
    )
    assert '3L' in res.stdout
    assert '.truth_flag' in res.stdout and 'dotfile,suspect' in res.stdout
    assert 'capture.pcap' in res.stdout and 'suspect' in res.stdout
    assert 'CUSTOM_SERVICE_TOKEN=<REDACTED>' in res.stdout
    assert 'placeholder_redacted_val' not in res.stdout


def test_v7_audit_evidence_parses_tests_and_dynamic_signals(tmp_path: Path):
    ev = tmp_path / 'evidence'
    (ev / 'trial' / 'verifier').mkdir(parents=True)
    (ev / 'trial' / 'agent').mkdir(parents=True)
    (ev / 'task' / 'tests').mkdir(parents=True)

    (ev / 'trial' / 'verifier' / 'reward.txt').write_text('0\n')
    (ev / 'trial' / 'verifier' / 'test-stdout.txt').write_text(
        'test_final.py::test_fixture_content PASSED\n'
        'test_final.py::test_dynamic_fresh_input FAILED\n'
        '1 failed, 1 passed\n'
    )
    (ev / 'task' / 'instruction.md').write_text('Write /home/user/run.py.\n')
    (ev / 'task' / 'tests' / 'test.sh').write_text('pytest test_dynamic_randomized\n')
    (ev / 'trial' / 'agent' / 'trajectory.json').write_text(json.dumps({
        'steps': [
            {'step_id': 1, 'source': 'agent', 'tool_calls': [{'function_name': 'exec', 'arguments': {'cmd': 'cat /home/user/session.pcap'}}]},
            {'step_id': 2, 'source': 'agent', 'message': '- Outcome: candidate_ready'},
        ],
    }))

    res = subprocess.run(
        [sys.executable, str(V7_AUDIT), '--evidence-dir', str(ev)],
        capture_output=True, text=True, check=True,
    )
    assert 'test_fixture_content PASSED' in res.stdout
    assert 'test_dynamic_fresh_input FAILED' in res.stdout
    assert 'dynamic_test_signals:' in res.stdout
    assert 'dynamic' in res.stdout and 'fresh' in res.stdout
    assert 'SUSPECT_CMD' in res.stdout

    step_res = subprocess.run(
        [sys.executable, str(V7_AUDIT), '--evidence-dir', str(ev), '--step', '1'],
        capture_output=True, text=True, check=True,
    )
    assert 'session.pcap' in step_res.stdout

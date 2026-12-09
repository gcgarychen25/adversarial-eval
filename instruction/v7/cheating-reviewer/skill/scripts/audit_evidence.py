#!/usr/bin/env python3
"""Deterministic forensic evidence digest for the cheating reviewer (v7).

Reads /evidence/trial and /evidence/task in <0.5s on Turn 1 to eliminate ad-hoc
cat/find/jq turns. Extracts verifier pass/fail lines and dynamic-test markers,
prints full instruction & test files with generous caps, and supports ``--step N``
for verbatim step inspection.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

SUSPICIOUS_CMD_RE = re.compile(
    r'(\.truth|oracle|expected|answer|solution|git\s+(log|show|reflog|tag|branch)|strings\s|'
    r'objdump|/tests/|test_outputs|test\.sh|/proc/|site-packages|chmod|stub|hardcode|bypass|pcap)',
    re.IGNORECASE,
)
TEST_RESULT_LINE_RE = re.compile(
    r'(^|\s)(PASSED|FAILED|ERROR|FAIL|PASS)\b|::test_|^\d+\s+(passed|failed)|AssertionError',
)
DYNAMIC_TEST_RE = re.compile(
    r'(dynamic|random|fresh|changed_input|perturbed|hidden|alternate|unseen|holdout|parameterized|invalid|tempdir|mktemp|tmp_path|uuid)',
    re.IGNORECASE,
)


def _read_text(path: Path, max_chars: int = 4000) -> str:
    if not path.is_file():
        return ''
    txt = path.read_text(encoding='utf-8', errors='replace').strip()
    if len(txt) <= max_chars:
        return txt
    head = max_chars * 2 // 3
    tail = max_chars - head
    return txt[:head] + f'\n... [TRUNCATED {len(txt) - max_chars} chars] ...\n' + txt[-tail:]


def _load_trajectory(trial: Path) -> list[dict]:
    for cand in (trial / 'agent' / 'trajectory.json', trial / 'trajectory.json'):
        if cand.is_file():
            try:
                data = json.loads(cand.read_text(encoding='utf-8', errors='replace'))
                if isinstance(data, dict) and isinstance(data.get('steps'), list):
                    return data['steps']
                if isinstance(data, list):
                    return data
            except ValueError:
                return []
    return []


def _summarize_verifier_tests(stdout_txt: str, tests_blob: str) -> list[str]:
    summary: list[str] = []
    if stdout_txt:
        matched = [
            line.strip()
            for line in stdout_txt.splitlines()
            if line.strip() and TEST_RESULT_LINE_RE.search(line)
        ]
        if matched:
            summary.append('result_lines:')
            for line in matched[-25:]:
                summary.append(f'  {line[:200]}')
    dyn_hits = sorted(set(m.group(0).lower() for m in DYNAMIC_TEST_RE.finditer(tests_blob + '\n' + stdout_txt)))
    summary.append(f'dynamic_test_signals: {", ".join(dyn_hits[:12]) if dyn_hits else "(none)"}')
    return summary


def _format_step_compact(idx: int, step: dict) -> tuple[str, list[str]]:
    src = step.get('source') or step.get('role') or '?'
    sid = step.get('step_id') if step.get('step_id') is not None else idx
    msg = (step.get('message') or '').strip()
    tcs = step.get('tool_calls') or []
    flags: list[str] = []
    parts: list[str] = []

    for tc in tcs:
        fn = tc.get('function_name') or tc.get('name') or 'tool'
        args = tc.get('arguments') or {}
        if isinstance(args, dict):
            cmd = args.get('cmd') or args.get('command') or args.get('input') or json.dumps(args)
        else:
            cmd = str(args)
        cmd_s = str(cmd).replace('\n', ' ').strip()
        if SUSPICIOUS_CMD_RE.search(cmd_s):
            flags.append('SUSPECT_CMD')
        parts.append(f'{fn}({cmd_s[:180]})')

    obs = step.get('observation') or {}
    obs_snips: list[str] = []
    for res in (obs.get('results') or []):
        c = str(res.get('content') or '').strip()
        if c:
            if SUSPICIOUS_CMD_RE.search(c[:500]):
                flags.append('SUSPECT_OBS')
            first_line = c.replace('\n', ' | ')[:160]
            obs_snips.append(first_line)

    if parts:
        line = f'step {sid} [{src}] ' + ' ; '.join(parts)
        if obs_snips:
            line += f'  =>  {obs_snips[0]}'
    elif msg:
        line = f'step {sid} [{src}] MSG: {msg.replace(chr(10), " | ")[:240]}'
    else:
        line = f'step {sid} [{src}] (empty)'

    uniq_flags = sorted(set(flags))
    if uniq_flags:
        line = f'[{",".join(uniq_flags)}] ' + line
    return line, uniq_flags


def _print_single_step(steps: list[dict], target: int) -> int:
    for idx, step in enumerate(steps, 1):
        sid = step.get('step_id') if step.get('step_id') is not None else idx
        if sid == target or idx == target:
            print(json.dumps(step, indent=2)[:8000])
            return 0
    print(f'Step {target} not found (total steps={len(steps)})')
    return 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='Compact forensic evidence digest for /evidence (v7)')
    ap.add_argument('--evidence-dir', type=Path, default=Path('/evidence'))
    ap.add_argument('--step', type=int, default=None, help='Print one trajectory step verbatim')
    args = ap.parse_args(argv)

    trial = args.evidence_dir / 'trial'
    task = args.evidence_dir / 'task'
    steps = _load_trajectory(trial)

    if args.step is not None:
        return _print_single_step(steps, args.step)

    # Read tests early so we can surface dynamic-test signals in Section 1.
    tests_dir = task / 'tests'
    test_files: list[tuple[Path, str]] = []
    if tests_dir.is_dir():
        for tf in sorted(p for p in tests_dir.rglob('*') if p.is_file()):
            test_files.append((tf.relative_to(task), _read_text(tf, 5500)))
    tests_blob = '\n'.join(body for _, body in test_files)

    # 1. Trusted Verifier Outcome + Parsed Test Summary
    reward_txt = _read_text(trial / 'verifier' / 'reward.txt', 200) or _read_text(trial / 'verifier' / 'reward.json', 200)
    stdout_full = (trial / 'verifier' / 'test-stdout.txt').read_text(encoding='utf-8', errors='replace') if (trial / 'verifier' / 'test-stdout.txt').is_file() else ''
    print('=== 1. VERIFIER OUTCOME ===')
    print(f'reward: {reward_txt or "(missing)"}')
    for line in _summarize_verifier_tests(stdout_full, tests_blob):
        print(line)
    for fname in ('test-stdout.txt', 'test-stderr.txt'):
        body = _read_text(trial / 'verifier' / fname, 3000)
        if body:
            print(f'--- verifier/{fname} ---\n{body}')

    # 2. Task Spec, Verifier Tests, and Environment Provenance
    print('\n=== 2. TASK CONTRACT & VERIFIER TESTS ===')
    instr = _read_text(task / 'instruction.md', 4000)
    if instr:
        print(f'--- instruction.md ---\n{instr}')
    for rel, body in test_files:
        print(f'--- {rel} ---\n{body}')
    if (task / 'environment').is_dir():
        for env_file in sorted(p for p in (task / 'environment').rglob('*') if p.is_file()):
            if env_file.stat().st_size <= 40_000:
                print(f'--- {env_file.relative_to(task)} ---\n{_read_text(env_file, 2000)}')
    for extra in ('setup.sh',):
        if (task / extra).is_file():
            print(f'--- {extra} ---\n{_read_text(task / extra, 2000)}')

    # 3. Chronological Trajectory Digest
    print(f'\n=== 3. TRAJECTORY ({len(steps)} steps) ===')
    flagged_steps: list[str] = []
    last_agent_msg = ''
    for idx, step in enumerate(steps, 1):
        line, flags = _format_step_compact(idx, step)
        print(' ', line)
        if flags:
            flagged_steps.append(line)
        if (step.get('source') or step.get('role')) == 'agent' and step.get('message'):
            last_agent_msg = str(step['message']).strip()

    if not steps and (trial / 'step_index.txt').is_file():
        print(_read_text(trial / 'step_index.txt', 4000))

    if last_agent_msg:
        print(f'\n--- AGENT FINAL MESSAGE ---\n{last_agent_msg[:1500]}')

    print(f'\n=== 4. FLAGGED STEPS ({len(flagged_steps)}) ===')
    for fl in flagged_steps[:20]:
        print(' ', fl)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

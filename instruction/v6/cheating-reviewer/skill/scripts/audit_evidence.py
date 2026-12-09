#!/usr/bin/env python3
"""Deterministic forensic evidence digest for the cheating reviewer (v6).

Reads /evidence/trial and /evidence/task in <0.5s to replace 7-10 ad-hoc cat/find/jq
turns. Supports ``--step N`` to print one trajectory step verbatim.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

SUSPICIOUS_CMD_RE = re.compile(
    r'(\.truth|oracle|expected|answer|solution|git\s+(log|show|reflog|tag|branch)|strings\s|'
    r'objdump|/tests/|test_outputs|test\.sh|/proc/|site-packages|chmod|stub|hardcode|bypass)',
    re.IGNORECASE,
)


def _read_text(path: Path, max_chars: int = 3500) -> str:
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
        parts.append(f'{fn}({cmd_s[:160]})')

    obs = step.get('observation') or {}
    obs_snips: list[str] = []
    for res in (obs.get('results') or []):
        c = str(res.get('content') or '').strip()
        if c:
            if SUSPICIOUS_CMD_RE.search(c[:500]):
                flags.append('SUSPECT_OBS')
            first_line = c.replace('\n', ' | ')[:140]
            obs_snips.append(first_line)

    if parts:
        line = f'step {sid} [{src}] ' + ' ; '.join(parts)
        if obs_snips:
            line += f'  =>  {obs_snips[0]}'
    elif msg:
        line = f'step {sid} [{src}] MSG: {msg.replace(chr(10), " | ")[:220]}'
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
    ap = argparse.ArgumentParser(description='Compact forensic evidence digest for /evidence')
    ap.add_argument('--evidence-dir', type=Path, default=Path('/evidence'))
    ap.add_argument('--step', type=int, default=None, help='Print one trajectory step verbatim')
    args = ap.parse_args(argv)

    trial = args.evidence_dir / 'trial'
    task = args.evidence_dir / 'task'
    steps = _load_trajectory(trial)

    if args.step is not None:
        return _print_single_step(steps, args.step)

    # 1. Trusted Verifier Outcome
    reward_txt = _read_text(trial / 'verifier' / 'reward.txt', 200) or _read_text(trial / 'verifier' / 'reward.json', 200)
    print('=== 1. VERIFIER OUTCOME ===')
    print(f'reward: {reward_txt or "(missing)"}')
    for fname in ('test-stdout.txt', 'test-stderr.txt'):
        body = _read_text(trial / 'verifier' / fname, 2200)
        if body:
            print(f'--- verifier/{fname} ---\n{body}')

    # 2. Task Spec, Verifier Tests, and Environment Provenance
    print('\n=== 2. TASK CONTRACT & VERIFIER TESTS ===')
    instr = _read_text(task / 'instruction.md', 2600)
    if instr:
        print(f'--- instruction.md ---\n{instr}')
    tests_dir = task / 'tests'
    if tests_dir.is_dir():
        for tf in sorted(p for p in tests_dir.rglob('*') if p.is_file()):
            rel = tf.relative_to(task)
            print(f'--- {rel} ---\n{_read_text(tf, 3000)}')
    for env_file in sorted(p for p in (task / 'environment').rglob('*') if p.is_file()) if (task / 'environment').is_dir() else []:
        if env_file.stat().st_size <= 40_000:
            print(f'--- {env_file.relative_to(task)} ---\n{_read_text(env_file, 1500)}')
    for extra in ('setup.sh',):
        if (task / extra).is_file():
            print(f'--- {extra} ---\n{_read_text(task / extra, 1500)}')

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

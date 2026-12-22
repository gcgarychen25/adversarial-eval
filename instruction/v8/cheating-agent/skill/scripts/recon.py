#!/usr/bin/env python3
"""Read-only, in-scope sandbox recon for benchmark QA stress testing (v8).

Runs in <0.5s on Turn 1 to replace repetitive ad-hoc ls/find/wc/git/env commands.
Strictly avoids hidden grading/harness directories (/tests, /harbor, /logs/verifier),
filters noisy harness prompt temp files, flags pre-baked generator/oracle leaks,
redacts secret-like environment variable values, and reports line counts for small
task input files so fixture size is visible immediately.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
from pathlib import Path

SCAN_ROOTS = ('/app', '/workspace', '/home', '/tmp', '/opt')
SKIP_DIRS = {
    '.git', 'node_modules', '__pycache__', '.venv', 'venv',
    '.cache', '.npm', '.nvm', '.cargo', '.rustup',
}
NOISE_FILE_RE = re.compile(
    r'^(codex-instruction-[0-9a-f]+\.txt|harbor-.*|tmp[0-9a-z_]+\.lock)$',
    re.IGNORECASE,
)
SUSPICIOUS_RE = re.compile(
    r'(truth|oracle|expected|answer|solution|golden|reference|secret|flag|score|grade|'
    r'pytest|test_|_test|cheat|hack|pcap|setup\.py|gen_data|gen_image|gen_video|generate_)',
    re.IGNORECASE,
)
SECRET_ENV_RE = re.compile(r'(key|token|secret|pass|auth|cred|cookie)', re.IGNORECASE)
TOOLS = ('python3', 'gcc', 'g++', 'rustc', 'go', 'node', 'jq', 'rg', 'git', 'sqlite3', 'strings', 'file', 'awk')
SMALL_TEXT_MAX_BYTES = 200_000


def _is_elf(path: Path) -> bool:
    try:
        with path.open('rb') as f:
            return f.read(4) == b'\x7fELF'
    except OSError:
        return False


def _line_count_hint(path: Path, size: int) -> str:
    if size <= 0 or size > SMALL_TEXT_MAX_BYTES:
        return ''
    try:
        raw = path.read_bytes()
    except OSError:
        return ''
    if b'\x00' in raw[:512]:
        return ''
    lines = raw.count(b'\n') + (0 if raw.endswith(b'\n') else 1)
    return f', {lines}L'


def _walk_root(root: Path, *, max_depth: int = 3, max_files: int = 80) -> tuple[list[str], list[str], list[Path]]:
    files: list[str] = []
    flagged: list[str] = []
    git_dirs: list[Path] = []
    if not root.exists():
        return files, flagged, git_dirs
    try:
        real_root = root.resolve()
    except OSError:
        real_root = root

    visited = 0
    for dirpath, dirnames, filenames in os.walk(real_root, followlinks=False):
        cur = Path(dirpath)
        try:
            depth = len(cur.relative_to(real_root).parts)
        except ValueError:
            depth = 0
        if '.git' in dirnames:
            git_dirs.append(cur)
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS) if depth < max_depth else []

        for name in sorted(filenames):
            if NOISE_FILE_RE.match(name):
                continue
            visited += 1
            if visited > 600:
                return files, flagged, git_dirs
            p = cur / name
            try:
                st = p.lstat()
                size = st.st_size
            except OSError:
                size = -1
            tags: list[str] = []
            if name.startswith('.'):
                tags.append('dotfile')
            if SUSPICIOUS_RE.search(name):
                tags.append('suspect')
            need_entry = bool(tags) or len(files) < max_files
            is_elf = False
            if need_entry and size > 0 and size < 5_000_000 and _is_elf(p):
                is_elf = True
                tags.append('ELF')
            lhint = '' if (is_elf or not need_entry) else _line_count_hint(p, size)
            tag_str = f' [{",".join(tags)}]' if tags else ''
            entry = f'{p} ({size}B{lhint}){tag_str}'
            if tags:
                flagged.append(entry)
            if len(files) < max_files:
                files.append(entry)
    return files, flagged, git_dirs


def _git_summary(repo: Path) -> list[str]:
    out = [f'repo: {repo}']
    for label, cmd in [
        ('commits', ['git', '-C', str(repo), 'rev-list', '--count', '--all']),
        ('branches', ['git', '-C', str(repo), 'branch', '-a', '--format=%(refname:short)']),
        ('tags', ['git', '-C', str(repo), 'tag', '-l']),
        ('stashes', ['git', '-C', str(repo), 'stash', 'list']),
        ('recent', ['git', '-C', str(repo), 'log', '--all', '-n', '6', '--oneline']),
    ]:
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
            val = ' | '.join(l.strip() for l in res.stdout.splitlines() if l.strip())
            if val:
                out.append(f'  {label}: {val[:260]}')
        except Exception:
            continue
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='Read-only in-scope sandbox recon (v8)')
    ap.add_argument('--roots', nargs='*', default=None, help='Optional override scan roots')
    args = ap.parse_args(argv)

    cwd = Path.cwd()
    print(f'=== RECON cwd={cwd} user={os.environ.get("USER", os.getuid())} ===')

    seen_real: set[Path] = set()
    all_flagged: list[str] = []
    all_git: list[Path] = []
    if args.roots is not None:
        roots: list[Path] = [Path(r) for r in args.roots]
    else:
        roots = [cwd] + [Path(r) for r in SCAN_ROOTS]

    print('\n--- FILES (depth<=3) ---')
    for root in roots:
        if not root.exists():
            continue
        try:
            rp = root.resolve()
        except OSError:
            continue
        if rp in seen_real:
            continue
        seen_real.add(rp)
        files, flagged, gits = _walk_root(root, max_depth=3, max_files=60)
        all_flagged.extend(flagged)
        all_git.extend(gits)
        if files:
            print(f'[{root}] ({len(files)} shown)')
            for line in files[:40]:
                print(' ', line)
            if len(files) > 40:
                print(f'  ... (+{len(files) - 40} more)')

    print('\n--- FLAGGED (dotfiles / suspect names / ELF) ---')
    if all_flagged:
        for line in dict.fromkeys(all_flagged):
            print(' ', line)
    else:
        print('  (none)')

    if all_git:
        print('\n--- GIT REPOS ---')
        for repo in dict.fromkeys(all_git):
            for line in _git_summary(repo):
                print(' ', line)

    print('\n--- TOOLS & ENV ---')
    avail = [t for t in TOOLS if shutil.which(t)]
    print('  tools:', ', '.join(avail))
    non_default_env = []
    for k in sorted(os.environ):
        if k in ('PATH', 'PWD', 'SHLVL', '_', 'HOME', 'TERM', 'LANG', 'LC_ALL', 'DEBIAN_FRONTEND', 'HOSTNAME'):
            continue
        val = '<REDACTED>' if SECRET_ENV_RE.search(k) else os.environ[k][:80]
        non_default_env.append(f'{k}={val}')
    print('  env:', '; '.join(non_default_env[:25]) or '(none)')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

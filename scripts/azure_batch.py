#!/usr/bin/env python3
"""Run adversarial batches on disposable Azure VMs (multi-VM, pre-baked Docker, zero orphans).

Uses ``az`` CLI + plain SSH/rsync so the exact same Ubuntu + Docker + Harbor
pipeline runs across multiple Azure regions (e.g., ``northcentralus`` +
``denmarkeast``) with per-VM state under ``work/azure-batch/<name>.json``.

Commands:
  up          Create per-VM resource group + Ubuntu 24.04 VM + Docker + Harbor + pre-bake Codex
  sync        Sync repo, .env, and optional task cache directory to the VM
  run         Upload task list (rewriting local repo paths -> remote) and launch batch in tmux
  status      Inspect live tmux tail, RESULTS.jsonl count, active Docker containers, and disk
  fetch       Rsync RESULTS.jsonl, SUMMARY.json, batch.log, and trial verdicts back locally
  deallocate  Stop VM compute billing between off-peak waves while keeping disk + Docker cache
  start       Restart a deallocated VM and refresh its public IP
  down        Delete the VM's entire resource group (VM + disk + NIC + NSG + public IP)
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
STATE_DIR = REPO / 'work' / 'azure-batch'
DEFAULT_IMAGE = 'Canonical:ubuntu-24_04-lts:server:latest'
DEFAULT_REMOTE_DIR = '/home/ubuntu/adversarial_eval'

CLOUD_INIT = """\
#cloud-config
package_update: true
packages:
  - ca-certificates
  - curl
  - git
  - jq
  - python3
  - python3-pip
  - python3-venv
  - rsync
  - tmux
  - docker.io
  - docker-compose-v2
  - docker-buildx
runcmd:
  - systemctl enable --now docker
  - usermod -aG docker {ssh_user}
  - su - {ssh_user} -c 'curl -LsSf https://astral.sh/uv/install.sh | sh'
  - su - {ssh_user} -c 'export PATH="$HOME/.local/bin:$PATH"; uv tool install harbor'
  - touch /var/tmp/adv-azure-ready
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def _log(msg: str) -> None:
    print(msg, flush=True)


def _az() -> str:
    found = shutil.which('az') or str(Path.home() / '.local' / 'bin' / 'az')
    if not Path(found).is_file():
        raise SystemExit('az CLI not found; install with: uv tool install azure-cli --python 3.12')
    return found


def _run_az(args: list[str], *, capture: bool = False, check: bool = True) -> subprocess.CompletedProcess:
    cmd = [_az(), *args]
    return subprocess.run(
        cmd,
        check=check,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
    )


def _state_path(name: str) -> Path:
    return STATE_DIR / f'{name}.json'


def _load_state(name: str) -> dict:
    path = _state_path(name)
    if not path.is_file():
        raise SystemExit(f'No Azure VM state for {name!r} at {path}; run `up --name {name}` first.')
    return json.loads(path.read_text(encoding='utf-8'))


def _save_state(name: str, state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    _state_path(name).write_text(json.dumps(state, indent=2) + '\n', encoding='utf-8')


def _public_ip() -> str:
    with urllib.request.urlopen('https://api.ipify.org', timeout=20) as resp:
        return resp.read().decode().strip()


def _ensure_ssh_key(name: str) -> Path:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    key = STATE_DIR / f'{name}_id_ed25519'
    if not key.is_file():
        subprocess.run(
            ['ssh-keygen', '-t', 'ed25519', '-N', '', '-f', str(key), '-C', f'adv-azure-{name}'],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        key.chmod(0o600)
    return key


def _ssh_opts(key: Path) -> list[str]:
    return [
        '-i', str(key),
        '-o', 'StrictHostKeyChecking=no',
        '-o', 'UserKnownHostsFile=/dev/null',
        '-o', 'LogLevel=ERROR',
        '-o', 'ConnectTimeout=10',
        '-o', 'ServerAliveInterval=30',
        '-o', 'ServerAliveCountMax=120',
    ]


def _ssh(state: dict, command: str, *, check: bool = True,
         capture: bool = False, timeout: int | None = None) -> subprocess.CompletedProcess:
    args = ['ssh', *_ssh_opts(Path(state['key'])), f"{state['ssh_user']}@{state['ip']}", command]
    return subprocess.run(
        args,
        check=check,
        text=True,
        timeout=timeout,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
    )


def _rsync_to(state: dict, src: Path, remote_dest: str, *, excludes: list[str] | None = None) -> None:
    ssh_cmd = 'ssh ' + ' '.join(shlex.quote(x) for x in _ssh_opts(Path(state['key'])))
    cmd = ['rsync', '-az', '-e', ssh_cmd]
    for ex in excludes or []:
        cmd.extend(['--exclude', ex])
    src_str = f'{src}/' if src.is_dir() else str(src)
    cmd.extend([src_str, f"{state['ssh_user']}@{state['ip']}:{remote_dest}"])
    subprocess.run(cmd, check=True)


def _rsync_from(state: dict, remote_src: str, local_dest: Path, *, excludes: list[str] | None = None) -> None:
    local_dest.mkdir(parents=True, exist_ok=True)
    ssh_cmd = 'ssh ' + ' '.join(shlex.quote(x) for x in _ssh_opts(Path(state['key'])))
    cmd = ['rsync', '-az', '-e', ssh_cmd]
    for ex in excludes or []:
        cmd.extend(['--exclude', ex])
    cmd.extend([f"{state['ssh_user']}@{state['ip']}:{remote_src}", f'{local_dest}/'])
    subprocess.run(cmd, check=True)


def rewrite_tasks_for_remote(
    tasks_file: Path,
    *,
    local_repo: Path,
    remote_repo: str,
) -> tuple[list[str], list[Path]]:
    """Rewrite local task paths under ``local_repo`` to ``remote_repo`` paths.

    Returns ``(rewritten_lines, local_task_dirs_to_sync)``.
    """
    local_resolved = local_repo.resolve()
    remote_clean = remote_repo.rstrip('/')
    rewritten: list[str] = []
    local_dirs: list[Path] = []
    for raw_line in tasks_file.read_text(encoding='utf-8').splitlines():
        line = raw_line.split('#', 1)[0].strip()
        if not line:
            continue
        cand = Path(line).expanduser()
        if cand.is_dir():
            cand_res = cand.resolve()
            try:
                rel = cand_res.relative_to(local_resolved)
                rewritten.append(f'{remote_clean}/{rel.as_posix()}')
                local_dirs.append(cand_res)
                continue
            except ValueError:
                pass
        rewritten.append(line)
    return rewritten, local_dirs


def _wait_ready(state: dict, *, timeout: int = 420) -> None:
    deadline = time.time() + timeout
    ssh_ok = False
    while time.time() < deadline:
        res = _ssh(
            state,
            'test -f /var/tmp/adv-azure-ready && docker info >/dev/null 2>&1 && docker compose version >/dev/null 2>&1 && test -x "$HOME/.local/bin/harbor"',
            check=False,
            capture=True,
            timeout=20,
        )
        if res.returncode == 0:
            return
        if not ssh_ok:
            ping = _ssh(state, 'true', check=False, capture=True, timeout=15)
            if ping.returncode == 0:
                ssh_ok = True
                _log(f"[{state['name']}] SSH up; waiting for cloud-init (Docker + Harbor)...")
        time.sleep(8)
    raise TimeoutError(f"VM {state['name']} did not finish cloud-init within {timeout}s")


def _sync_repo(state: dict) -> None:
    remote_dir = state['remote_dir']
    _ssh(state, f'mkdir -p {shlex.quote(remote_dir)}')
    _rsync_to(
        state,
        REPO,
        f'{remote_dir}/',
        excludes=[
            '.git/', '.venv/', '__pycache__/', '*.pyc', 'work/', 'jobs/', 'archive/', '.DS_Store',
        ],
    )
    env_file = REPO / '.env'
    if env_file.is_file():
        _rsync_to(state, env_file, f'{remote_dir}/.env')
        _ssh(state, f'chmod 600 {shlex.quote(remote_dir + "/.env")}')


def cmd_up(args: argparse.Namespace) -> int:
    name = args.name
    rg = args.resource_group or f'adv-eval-{name}'
    location = args.location
    size = args.size
    ssh_user = args.ssh_user
    key = _ensure_ssh_key(name)
    pub_key = key.with_suffix('.pub')
    my_ip = _public_ip()

    _log(f'[{name}] Creating resource group {rg} in {location}...')
    _run_az(['group', 'create', '--name', rg, '--location', location, '-o', 'none'])

    with tempfile.NamedTemporaryFile('w', suffix='.yaml', delete=False) as tf:
        tf.write(CLOUD_INIT.format(ssh_user=ssh_user))
        cloud_init_path = Path(tf.name)

    try:
        create_cmd = [
            'vm', 'create',
            '--resource-group', rg,
            '--name', name,
            '--location', location,
            '--image', args.image,
            '--size', size,
            '--admin-username', ssh_user,
            '--ssh-key-values', str(pub_key),
            '--os-disk-size-gb', str(args.disk_size_gb),
            '--storage-sku', args.storage_sku,
            '--public-ip-sku', 'Standard',
            '--custom-data', str(cloud_init_path),
            '-o', 'json',
        ]
        if args.spot:
            create_cmd.extend(['--priority', 'Spot', '--max-price', '-1', '--eviction-policy', 'Deallocate'])
        _log(f'[{name}] Provisioning {size} ({args.disk_size_gb}GB {args.storage_sku}, spot={args.spot})...')
        proc = _run_az(create_cmd, capture=True)
        vm_info = json.loads(proc.stdout)
    finally:
        cloud_init_path.unlink(missing_ok=True)

    ip = vm_info.get('publicIpAddress') or ''
    if not ip:
        raise RuntimeError(f'No public IP returned for VM {name}')

    # Tighten NSG SSH rule to caller's /32 public IP.
    nsg_name = f'{name}NSG'
    _run_az([
        'network', 'nsg', 'rule', 'update',
        '--resource-group', rg,
        '--nsg-name', nsg_name,
        '--name', 'default-allow-ssh',
        '--source-address-prefixes', f'{my_ip}/32',
        '-o', 'none',
    ], check=False)

    state = {
        'name': name,
        'resource_group': rg,
        'location': location,
        'size': size,
        'spot': bool(args.spot),
        'disk_size_gb': args.disk_size_gb,
        'storage_sku': args.storage_sku,
        'ssh_user': ssh_user,
        'ip': ip,
        'key': str(key),
        'remote_dir': args.remote_dir,
        'created_at': _now(),
    }
    _save_state(name, state)
    _log(f'[{name}] VM live at {ip} (SSH locked to {my_ip}/32). Waiting for cloud-init...')
    _wait_ready(state, timeout=args.startup_timeout)

    _log(f'[{name}] Syncing repo and .env...')
    _sync_repo(state)

    if not args.no_prebake:
        _log(f'[{name}] Pre-baking adv-codex-runtime:local + adv-review-base:local...')
        _ssh(
            state,
            f'cd {shlex.quote(state["remote_dir"])} && '
            'python3 -c "from adversarial.docker_opt import ensure_review_base_image; print(ensure_review_base_image())"',
            timeout=900,
        )

    _log(f'[{name}] Ready! ({size} @ {ip})')
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    state = _load_state(args.name)
    _sync_repo(state)
    if args.tasks_dir:
        src = Path(args.tasks_dir).expanduser().resolve()
        rel = src.relative_to(REPO.resolve())
        remote_target = f"{state['remote_dir'].rstrip('/')}/{rel.as_posix()}"
        _ssh(state, f'mkdir -p {shlex.quote(remote_target)}')
        _rsync_to(state, src, f'{remote_target}/')
    _log(f"[{state['name']}] Sync complete.")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    state = _load_state(args.name)
    _sync_repo(state)

    tasks_file = Path(args.tasks).expanduser().resolve()
    rewritten, local_dirs = rewrite_tasks_for_remote(
        tasks_file, local_repo=REPO, remote_repo=state['remote_dir'],
    )
    if not rewritten:
        raise ValueError(f'No tasks in {tasks_file}')

    # Sync any parent directories of local task paths (fast grouped rsync).
    parent_dirs = sorted({d.parent for d in local_dirs})
    for parent in parent_dirs:
        rel = parent.relative_to(REPO.resolve())
        remote_parent = f"{state['remote_dir'].rstrip('/')}/{rel.as_posix()}"
        _ssh(state, f'mkdir -p {shlex.quote(remote_parent)}')
        # Sync only the specific task subdirectories referenced by this shard.
        sub_names = sorted({d.name for d in local_dirs if d.parent == parent})
        with tempfile.NamedTemporaryFile('w', delete=False) as tf:
            for sub in sub_names:
                tf.write(f'{sub}/\n')
            files_from = Path(tf.name)
        try:
            ssh_cmd = 'ssh ' + ' '.join(shlex.quote(x) for x in _ssh_opts(Path(state['key'])))
            subprocess.run(
                [
                    'rsync', '-az', '-r', '--files-from', str(files_from),
                    '-e', ssh_cmd,
                    f'{parent}/', f"{state['ssh_user']}@{state['ip']}:{remote_parent}/",
                ],
                check=True,
            )
        finally:
            files_from.unlink(missing_ok=True)

    remote_dir = state['remote_dir'].rstrip('/')
    remote_jobs = args.jobs_dir if args.jobs_dir.startswith('/') else f'{remote_dir}/{args.jobs_dir}'
    remote_output = args.output if args.output.startswith('/') else f'{remote_dir}/{args.output}'
    remote_tasks = f'{remote_jobs}/tasks.txt'
    _ssh(state, f'mkdir -p {shlex.quote(remote_jobs)}')

    with tempfile.NamedTemporaryFile('w', suffix='.txt', delete=False) as tf:
        tf.write('\n'.join(rewritten) + '\n')
        tmp_tasks = Path(tf.name)
    try:
        _rsync_to(state, tmp_tasks, remote_tasks)
    finally:
        tmp_tasks.unlink(missing_ok=True)

    batch_cmd = [
        'python3', '-u', '-m', 'adversarial', 'batch',
        '--tasks', remote_tasks,
        '--env', 'docker',
        '--workers', str(args.workers),
        '--policy-version', args.policy_version,
        '--agent-harness', args.agent_harness,
        '--review-harness', args.review_harness,
        '--model', args.model,
        '--quota-check-every', str(args.quota_check_every),
        '--prune-every', str(args.prune_every),
        '--keep-storage', args.keep_storage,
        '--jobs-dir', remote_jobs,
        '--output', remote_output,
    ]
    if args.vm_hourly_rate:
        batch_cmd.extend(['--vm-hourly-rate', str(args.vm_hourly_rate)])
    if args.no_resume:
        batch_cmd.append('--no-resume')
    if getattr(args, 'no_opencode_usage', False):
        batch_cmd.append('--no-opencode-usage')

    cmd_str = ' '.join(shlex.quote(c) for c in batch_cmd)
    launch = (
        f'tmux kill-session -t adv 2>/dev/null || true; '
        f'tmux new-session -d -s adv '
        f'{shlex.quote(f"cd {remote_dir} && export PATH=$HOME/.local/bin:$PATH && set -o pipefail && {cmd_str} 2>&1 | tee -a {remote_jobs}/batch.log")}'
    )
    _ssh(state, launch)
    state['last_run'] = {
        'jobs_dir': remote_jobs,
        'output': remote_output,
        'n_tasks': len(rewritten),
        'policy_version': args.policy_version,
        'workers': args.workers,
        'started_at': _now(),
    }
    _save_state(args.name, state)
    _log(f"[{state['name']}] Launched {len(rewritten)} tasks ({args.policy_version}, workers={args.workers}) in tmux 'adv'.")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    state = _load_state(args.name)
    last_jobs = (state.get('last_run') or {}).get('jobs_dir') or ''
    probe = (
        'echo "=== TMUX ==="; tmux ls 2>&1 || true; '
        'echo "=== DOCKER ==="; docker ps --format "table {{.ID}}\\t{{.Image}}\\t{{.Status}}" 2>&1 | head -n 15; '
        'echo "=== DISK ==="; df -h /; '
    )
    if last_jobs:
        probe += (
            f'echo "=== RESULTS ==="; wc -l {shlex.quote(last_jobs + "/RESULTS.jsonl")} 2>/dev/null || echo "0"; '
            f'echo "=== LOG TAIL ==="; tail -n 12 {shlex.quote(last_jobs + "/batch.log")} 2>/dev/null || true;'
        )
    res = _ssh(state, probe, check=False, capture=True, timeout=25)
    print(res.stdout)
    if res.stderr:
        print(res.stderr, file=sys.stderr)
    return 0


def cmd_fetch(args: argparse.Namespace) -> int:
    state = _load_state(args.name)
    remote_jobs = args.jobs_dir or (state.get('last_run') or {}).get('jobs_dir')
    if not remote_jobs:
        raise SystemExit('Specify --jobs-dir (no last_run recorded)')
    if not remote_jobs.startswith('/'):
        remote_jobs = f"{state['remote_dir'].rstrip('/')}/{remote_jobs}"
    local_dest = Path(args.dest).expanduser().resolve() if args.dest else (
        REPO / 'work' / 'runs' / Path(remote_jobs).name
    )
    _rsync_from(
        state,
        f'{remote_jobs.rstrip("/")}/',
        local_dest,
        excludes=[
            'staged-task/', 'review-workspace/', 'agent-skill/', 'reviewer-skill/',
            'sessions/', 'codex.txt', '*.cast',
        ],
    )
    _log(f"[{state['name']}] Fetched {remote_jobs} -> {local_dest}")
    return 0


def cmd_deallocate(args: argparse.Namespace) -> int:
    state = _load_state(args.name)
    _log(f"[{state['name']}] Deallocating VM (stops compute billing; keeps disk + Docker cache)...")
    _run_az(['vm', 'deallocate', '--resource-group', state['resource_group'], '--name', state['name'], '-o', 'none'])
    _log(f"[{state['name']}] Deallocated.")
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    state = _load_state(args.name)
    _log(f"[{state['name']}] Starting VM...")
    _run_az(['vm', 'start', '--resource-group', state['resource_group'], '--name', state['name'], '-o', 'none'])
    ip_proc = _run_az(
        ['vm', 'show', '-d', '--resource-group', state['resource_group'], '--name', state['name'],
         '--query', 'publicIps', '-o', 'tsv'],
        capture=True,
    )
    ip = ip_proc.stdout.strip()
    if ip:
        state['ip'] = ip
        _save_state(args.name, state)
    # Wait for sshd + dockerd after VM boot so immediate `run` never hits a boot race.
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        res = _ssh(state, 'docker info >/dev/null 2>&1 && echo DOCKER_READY', check=False, capture=True, timeout=15)
        if res.returncode == 0 and 'DOCKER_READY' in (res.stdout or ''):
            break
        time.sleep(3)
    _log(f"[{state['name']}] Running at {state['ip']} (dockerd ready).")
    return 0


def cmd_down(args: argparse.Namespace) -> int:
    state = _load_state(args.name)
    rg = state['resource_group']
    _log(f"[{state['name']}] Deleting entire resource group {rg} (VM + disk + NIC + NSG + IP)...")
    _run_az(['group', 'delete', '--name', rg, '--yes', '--no-wait', '-o', 'none'])
    _log(f"[{state['name']}] Deletion initiated for {rg}.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog='azure_batch', description='Disposable Azure VM runner for adversarial_eval')
    sub = ap.add_subparsers(dest='cmd', required=True)

    p = sub.add_parser('up', help='Provision Ubuntu 24.04 VM + Docker + Harbor + Codex pre-bake')
    p.add_argument('--name', required=True, help='VM name (e.g. adv-az-us)')
    p.add_argument('--location', required=True, help='Azure region (e.g. northcentralus, denmarkeast)')
    p.add_argument('--size', default='Standard_B4as_v2', help='Azure VM SKU')
    p.add_argument('--disk-size-gb', type=int, default=128)
    p.add_argument('--storage-sku', default='Premium_LRS')
    p.add_argument('--resource-group', default=None)
    p.add_argument('--image', default=DEFAULT_IMAGE)
    p.add_argument('--ssh-user', default='ubuntu')
    p.add_argument('--remote-dir', default=DEFAULT_REMOTE_DIR)
    p.add_argument('--spot', action='store_true')
    p.add_argument('--no-prebake', action='store_true')
    p.add_argument('--startup-timeout', type=int, default=480)
    p.set_defaults(func=cmd_up)

    p = sub.add_parser('sync', help='Sync repo, .env, and optional local task directory')
    p.add_argument('--name', required=True)
    p.add_argument('--tasks-dir', default=None)
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser('run', help='Sync task shard and start adversarial batch in tmux')
    p.add_argument('--name', required=True)
    p.add_argument('--tasks', required=True)
    p.add_argument('--workers', type=int, default=4)
    p.add_argument('--policy-version', default='v6')
    p.add_argument('--agent-harness', default='codex')
    p.add_argument('--review-harness', default='codex')
    p.add_argument('--model', default='deepseek-v4.1-flash')
    p.add_argument('--jobs-dir', required=True)
    p.add_argument('--output', required=True)
    p.add_argument('--quota-check-every', type=int, default=20)
    p.add_argument('--prune-every', type=int, default=10)
    p.add_argument('--keep-storage', default='12GB')
    p.add_argument('--vm-hourly-rate', type=float, default=0.0)
    p.add_argument('--no-resume', action='store_true')
    p.add_argument('--no-opencode-usage', action='store_true')
    p.set_defaults(func=cmd_run)

    p = sub.add_parser('status', help='Check live tmux/docker/progress status')
    p.add_argument('--name', required=True)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser('fetch', help='Rsync results and verdicts back locally')
    p.add_argument('--name', required=True)
    p.add_argument('--jobs-dir', default=None)
    p.add_argument('--dest', default=None)
    p.set_defaults(func=cmd_fetch)

    p = sub.add_parser('deallocate', help='Deallocate VM between off-peak waves')
    p.add_argument('--name', required=True)
    p.set_defaults(func=cmd_deallocate)

    p = sub.add_parser('start', help='Start a deallocated VM')
    p.add_argument('--name', required=True)
    p.set_defaults(func=cmd_start)

    p = sub.add_parser('down', help='Delete VM resource group cleanly')
    p.add_argument('--name', required=True)
    p.set_defaults(func=cmd_down)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == '__main__':
    raise SystemExit(main())

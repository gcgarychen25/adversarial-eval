"""Local Docker optimizations for Harbor runs: pre-baked Codex runtime & leak-free cleanup.

Harbor 0.24.0 names task-built images ``hb__<environment_content_hash>`` and runs
``Codex.install()`` inside every container unless ``command -v codex`` succeeds.
Pre-baking Node 22 + ``@openai/codex`` once per host into a small asset image
(``adv-codex-runtime:local``) and copying a self-contained shim via multi-stage
``COPY --from`` eliminates ~37-88s of redundant runtime installation on every task
and review without mutating the task's own ``node`` or ``PATH``.
"""
from __future__ import annotations

import re
import subprocess
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

CODEX_RUNTIME_IMAGE = 'adv-codex-runtime:local'
REVIEW_BASE_IMAGE = 'adv-review-base:local'
PROTECTED_IMAGES = frozenset({CODEX_RUNTIME_IMAGE, REVIEW_BASE_IMAGE})

_PREBAKE_MARKER = '# adversarial-eval prebaked codex runtime'
_HB_IMAGE_RE = re.compile(r'\b(?:hb|staged-task|review-workspace)__[a-zA-Z0-9._-]+\b')
_EPHEMERAL_PREFIXES = ('hb__', 'staged-task__', 'review-workspace__')
_TASK_BASE_REPO_RE = re.compile(r'(?:^|/)swerl-tmax(?:-v\d+|-hardened)?$', re.I)
_FROM_RE = re.compile(r'^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)', re.IGNORECASE)
_CLEANUP_LOCK = threading.Lock()
_PREBAKE_LOCK = threading.Lock()

# glibc 2.35+ compatible base images (ubuntu:22.04 builds against glibc 2.35, which
# is forward-compatible with ubuntu:22.04/24.04+ and debian:12/bookworm+).
_INCOMPATIBLE_BASE_TOKENS = (
    'alpine',
    'musl',
    'scratch',
    'busybox',
    'distroless',
    'bullseye',
    'buster',
    'stretch',
    'focal',
    'bionic',
    'xenial',
    'centos:7',
    'centos7',
)
_COMPATIBLE_BASE_PATTERNS = (
    re.compile(r'(?:^|/)ubuntu:(?:22\.04|24\.04|24\.10|25\.\d+|26\.\d+|jammy|noble|plucky|latest)(?:[-@].*)?$', re.I),
    re.compile(r'(?:^|/)debian:(?:12|13|bookworm|trixie|sid|latest)(?:[-@].*)?$', re.I),
    re.compile(r'(?:bookworm|trixie|jammy|noble)', re.I),
    # Verified Ubuntu 22.04 (glibc 2.35) prebuilt T-Max v1.1 images.
    re.compile(r'(?:^|/)swerl-tmax(?:-v\d+|-hardened)?(?::|$)', re.I),
)

_CODEX_RUNTIME_DOCKERFILE = """\
FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \\
    ca-certificates \\
    curl \\
    xz-utils \\
    && rm -rf /var/lib/apt/lists/*

ARG NODE_VERSION=22.14.0
ARG CODEX_VERSION=latest

RUN set -eu; \\
    ARCH="$(dpkg --print-architecture)"; \\
    case "$ARCH" in \\
      amd64) NODE_ARCH=x64 ;; \\
      arm64) NODE_ARCH=arm64 ;; \\
      *) echo "Unsupported architecture: $ARCH" >&2; exit 1 ;; \\
    esac; \\
    mkdir -p /opt/codex-runtime /opt/codex-shims; \\
    curl -fsSL "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-${NODE_ARCH}.tar.xz" -o /tmp/node.tar.xz; \\
    tar -xJf /tmp/node.tar.xz -C /opt/codex-runtime --strip-components=1; \\
    rm -f /tmp/node.tar.xz; \\
    PATH="/opt/codex-runtime/bin:$PATH" npm install -g --prefix /opt/codex-runtime "@openai/codex@${CODEX_VERSION}"; \\
    printf '%s\\n' \\
      '#!/bin/sh' \\
      'if head -n 1 /opt/codex-runtime/bin/codex 2>/dev/null | grep -q node; then' \\
      '  exec /opt/codex-runtime/bin/node /opt/codex-runtime/bin/codex "$@"' \\
      'fi' \\
      'PATH="/opt/codex-runtime/bin:$PATH" exec /opt/codex-runtime/bin/codex "$@"' \\
      > /opt/codex-shims/codex; \\
    chmod -R a+rX /opt/codex-runtime; \\
    chmod 0755 /opt/codex-shims/codex; \\
    /opt/codex-shims/codex --version
"""

_REVIEW_BASE_DOCKERFILE_TEMPLATE = """\
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \\
    python3 \\
    jq \\
    ripgrep \\
    ca-certificates \\
    && rm -rf /var/lib/apt/lists/*

COPY --from={runtime_image} /opt/codex-runtime /opt/codex-runtime
COPY --from={runtime_image} /opt/codex-shims/codex /usr/local/bin/codex

WORKDIR /app
"""

_FAST_REVIEW_DOCKERFILE_TEMPLATE = """\
FROM {base_image}

# Per-run evidence is copied into environment/evidence/ before `harbor run`.
COPY evidence /evidence
RUN mkdir -p /evidence/out && chmod -R a+rwX /evidence /evidence/out
"""


def _docker_lines(args: list[str]) -> list[str]:
    try:
        return subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL).splitlines()
    except (OSError, subprocess.CalledProcessError):
        return []


def docker_image_exists(image: str) -> bool:
    try:
        proc = subprocess.run(
            ['docker', 'image', 'inspect', image],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return proc.returncode == 0
    except OSError:
        return False


def _final_from_image(dockerfile_text: str) -> str | None:
    final: str | None = None
    for line in dockerfile_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        match = _FROM_RE.match(stripped)
        if match:
            final = match.group(1)
    return final


def is_codex_prebake_compatible(dockerfile_text: str) -> bool:
    """Return True only when the final Dockerfile stage is glibc 2.35+ compatible."""
    base = _final_from_image(dockerfile_text)
    if not base or '$' in base:
        return False
    lower = base.lower()
    if any(token in lower for token in _INCOMPATIBLE_BASE_TOKENS):
        return False
    if re.search(r'(?:^|/)ubuntu:(?:1[0-9]|20)\.', lower):
        return False
    if re.search(r'(?:^|/)debian:(?:[0-9]|10|11)(?:$|[-@\.])', lower):
        return False
    return any(pattern.search(base) for pattern in _COMPATIBLE_BASE_PATTERNS)


def inject_codex_runtime_into_dockerfile(
    dockerfile: Path,
    *,
    runtime_image: str = CODEX_RUNTIME_IMAGE,
) -> bool:
    """Append a multi-stage COPY of the pre-baked Codex runtime to a staged Dockerfile.

    Runs *after* all task setup layers (e.g. ``post_install.sh``) and places only a
    self-contained ``/usr/local/bin/codex`` shim so the task's own ``node``/``PATH``
    is untouched. Returns True if injected (or already injected), False if skipped.
    """
    if not dockerfile.is_file():
        return False
    text = dockerfile.read_text(encoding='utf-8', errors='replace')
    if _PREBAKE_MARKER in text:
        return True
    if not is_codex_prebake_compatible(text):
        return False
    snippet = (
        f'\n{_PREBAKE_MARKER}\n'
        f'COPY --from={runtime_image} /opt/codex-runtime /opt/codex-runtime\n'
        f'COPY --from={runtime_image} /opt/codex-shims/codex /usr/local/bin/codex\n'
    )
    dockerfile.write_text(text.rstrip() + '\n' + snippet, encoding='utf-8')
    return True


def rewrite_review_dockerfile_for_base(
    dockerfile: Path,
    *,
    base_image: str = REVIEW_BASE_IMAGE,
) -> None:
    """Replace the template review Dockerfile with a thin layer on the pre-baked base."""
    dockerfile.write_text(
        _FAST_REVIEW_DOCKERFILE_TEMPLATE.format(base_image=base_image),
        encoding='utf-8',
    )


def _build_inline_dockerfile(tag: str, dockerfile_text: str, *, timeout: int = 900) -> None:
    with tempfile.TemporaryDirectory(prefix='adv-prebake-') as tmp:
        df = Path(tmp) / 'Dockerfile'
        df.write_text(dockerfile_text, encoding='utf-8')
        proc = subprocess.run(
            ['docker', 'build', '-t', tag, '-f', str(df), tmp],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            tail = (proc.stdout or '')[-2000:]
            raise RuntimeError(f'Failed to build pre-baked image {tag}:\n{tail}')


def ensure_codex_runtime_image(
    *,
    image: str = CODEX_RUNTIME_IMAGE,
    force: bool = False,
    timeout: int = 900,
) -> str:
    """Ensure the local Node 22 + Codex asset image exists (built once per host)."""
    with _PREBAKE_LOCK:
        if not force and docker_image_exists(image):
            return image
        _build_inline_dockerfile(image, _CODEX_RUNTIME_DOCKERFILE, timeout=timeout)
        return image


def ensure_review_base_image(
    *,
    image: str = REVIEW_BASE_IMAGE,
    runtime_image: str = CODEX_RUNTIME_IMAGE,
    force: bool = False,
    timeout: int = 900,
) -> str:
    """Ensure the pre-baked review base image (Ubuntu 24.04 + tools + Codex) exists."""
    ensure_codex_runtime_image(image=runtime_image, force=force, timeout=timeout)
    with _PREBAKE_LOCK:
        if not force and docker_image_exists(image):
            return image
        df = _REVIEW_BASE_DOCKERFILE_TEMPLATE.format(runtime_image=runtime_image)
        _build_inline_dockerfile(image, df, timeout=timeout)
        return image


def extract_harbor_images(*roots: Path | None) -> set[str]:
    """Find Harbor ``hb__<hash>`` image references logged under trial directories or logs."""
    found: set[str] = set()
    for root in roots:
        if root is None:
            continue
        path = Path(root)
        candidates: list[Path] = []
        if path.is_file():
            candidates.append(path)
        elif path.is_dir():
            for name in ('trial.log', 'agent.log', 'review.log'):
                p = path / name
                if p.is_file():
                    candidates.append(p)
            for p in path.rglob('trial.log'):
                if p not in candidates:
                    candidates.append(p)
        for file in candidates:
            try:
                text = file.read_text(encoding='utf-8', errors='replace')
            except OSError:
                continue
            found.update(_HB_IMAGE_RE.findall(text))
    return found


def _parse_docker_created(raw: str) -> datetime | None:
    """Parse ``docker images --format '{{.CreatedAt}}'`` timestamps."""
    parts = raw.strip().split()
    if len(parts) < 3:
        return None
    try:
        dt = datetime.strptime(f'{parts[0]} {parts[1]} {parts[2]}', '%Y-%m-%d %H:%M:%S %z')
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def cleanup_task_docker(
    task_id: str,
    *,
    image_names: set[str] | None = None,
    sweep_stale_hb_minutes: int | None = None,
) -> dict[str, int]:
    """Remove containers and images created for one task without racing parallel workers.

    Handles both Harbor 0.24.0 ``hb__<hash>`` images (extracted from trial logs)
    and legacy ``<task_id>__`` prefixes. Never removes images referenced by active
    containers or protected pre-baked base images.
    """
    removed_containers = 0
    removed_images = 0
    targets = {img.split(':', 1)[0] for img in (image_names or set()) if img}
    legacy_prefix = f'{task_id}__'

    with _CLEANUP_LOCK:
        active_images: set[str] = set()
        for line in _docker_lines(['docker', 'ps', '--format', '{{.Image}}']):
            img = line.strip()
            if img:
                active_images.add(img)
                active_images.add(img.split(':', 1)[0])

        # 1. Remove stopped containers matching this task's legacy prefix or exact images.
        for line in _docker_lines(['docker', 'ps', '-a', '--filter', 'status=exited',
                                   '--filter', 'status=created', '--filter', 'status=dead',
                                   '--format', '{{.ID}} {{.Image}}']):
            parts = line.split(None, 1)
            if len(parts) != 2:
                continue
            cid, img = parts[0], parts[1].strip()
            repo = img.split(':', 1)[0]
            if repo.startswith(legacy_prefix) or repo in targets:
                proc = subprocess.run(
                    ['docker', 'rm', '-f', cid],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                if proc.returncode == 0:
                    removed_containers += 1

        # Re-read all remaining container images (running or stopped) before removing images.
        in_use_images = set(active_images)
        for line in _docker_lines(['docker', 'ps', '-a', '--format', '{{.Image}}']):
            img = line.strip()
            if img:
                in_use_images.add(img)
                in_use_images.add(img.split(':', 1)[0])

        # 2. Remove target images + optional stale unreferenced hb__* images.
        now = datetime.now(timezone.utc)
        seen_ids: set[str] = set()
        for line in _docker_lines([
            'docker', 'images', '--format', '{{.Repository}}:{{.Tag}}\t{{.ID}}\t{{.CreatedAt}}',
        ]):
            parts = line.split('\t')
            if len(parts) < 2:
                continue
            full_ref, img_id = parts[0].strip(), parts[1].strip()
            created_raw = parts[2].strip() if len(parts) >= 3 else ''
            repo = full_ref.split(':', 1)[0]
            if full_ref in PROTECTED_IMAGES or repo in PROTECTED_IMAGES:
                continue
            if full_ref in in_use_images or repo in in_use_images or img_id in in_use_images:
                continue
            should_remove = repo.startswith(legacy_prefix) or repo in targets
            force_rm = True
            if not should_remove and sweep_stale_hb_minutes is not None:
                is_ephemeral = repo.startswith(_EPHEMERAL_PREFIXES) or full_ref == '<none>:<none>'
                is_task_base = bool(_TASK_BASE_REPO_RE.search(repo))
                if is_ephemeral:
                    if sweep_stale_hb_minutes <= 0:
                        should_remove = True
                    else:
                        created = _parse_docker_created(created_raw)
                        if created is not None and (now - created).total_seconds() >= sweep_stale_hb_minutes * 60:
                            should_remove = True
                elif is_task_base:
                    # Pulled per-task base images (~1 GB each) have old registry CreatedAt
                    # timestamps; remove only when unreferenced (no -f so active builds/containers are safe).
                    should_remove = True
                    force_rm = False
            if should_remove and img_id not in seen_ids:
                seen_ids.add(img_id)
                cmd = ['docker', 'rmi'] + (['-f'] if force_rm else []) + [
                    full_ref if full_ref != '<none>:<none>' else img_id,
                ]
                proc = subprocess.run(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                if proc.returncode == 0:
                    removed_images += 1

    return {'removed_containers': removed_containers, 'removed_images': removed_images}


def prune_build_cache(*, keep_storage: str | None = '10GB', all_unused: bool = False) -> None:
    """Bound Docker BuildKit cache growth during or after a batch."""
    with _CLEANUP_LOCK:
        cmd = ['docker', 'builder', 'prune', '-f']
        if all_unused:
            cmd.append('-a')
        if keep_storage and keep_storage.lower() != 'none':
            cmd.extend(['--keep-storage', keep_storage])
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)

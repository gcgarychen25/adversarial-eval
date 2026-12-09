"""Unit tests for pre-baked Codex runtime injection and Harbor hb__* Docker cleanup."""
from __future__ import annotations

import subprocess
from pathlib import Path

from adversarial import docker_opt
from adversarial.docker_opt import (
    CODEX_RUNTIME_IMAGE,
    REVIEW_BASE_IMAGE,
    _CODEX_RUNTIME_DOCKERFILE,
    cleanup_task_docker,
    extract_harbor_images,
    inject_codex_runtime_into_dockerfile,
    is_codex_prebake_compatible,
    rewrite_review_dockerfile_for_base,
)


def test_codex_prebake_compatibility_matrix():
    assert is_codex_prebake_compatible('FROM ubuntu:22.04\nRUN echo hi\n')
    assert is_codex_prebake_compatible('FROM --platform=linux/amd64 ubuntu:24.04 AS runtime\n')
    assert is_codex_prebake_compatible('FROM debian:bookworm-slim\n')
    assert is_codex_prebake_compatible('FROM python:3.12-bookworm\n')
    assert is_codex_prebake_compatible('FROM ubuntu:20.04 AS build\nFROM ubuntu:22.04\n')

    # Incompatible (musl, scratch, older glibc < 2.35, dynamic ARG)
    assert not is_codex_prebake_compatible('FROM alpine:3.20\n')
    assert not is_codex_prebake_compatible('FROM python:3.12-alpine\n')
    assert not is_codex_prebake_compatible('FROM ubuntu:20.04\n')
    assert not is_codex_prebake_compatible('FROM debian:11-slim\n')
    assert not is_codex_prebake_compatible('FROM debian:bullseye\n')
    assert not is_codex_prebake_compatible('FROM scratch\n')
    assert not is_codex_prebake_compatible('FROM $BASE_IMAGE\n')


def test_inject_codex_runtime_idempotent_and_preserves_post_install(tmp_path: Path):
    df = tmp_path / 'Dockerfile'
    original = 'FROM ubuntu:22.04\nCOPY post_install.sh /tmp/post_install.sh\nRUN bash /tmp/post_install.sh\n'
    df.write_text(original)

    assert inject_codex_runtime_into_dockerfile(df) is True
    updated = df.read_text()
    assert updated.index('RUN bash /tmp/post_install.sh') < updated.index('COPY --from=')
    assert f'COPY --from={CODEX_RUNTIME_IMAGE} /opt/codex-runtime /opt/codex-runtime' in updated
    assert f'COPY --from={CODEX_RUNTIME_IMAGE} /opt/codex-shims/codex /usr/local/bin/codex' in updated

    # Second call is a no-op
    assert inject_codex_runtime_into_dockerfile(df) is True
    assert df.read_text() == updated


def test_inject_codex_runtime_skips_alpine(tmp_path: Path):
    df = tmp_path / 'Dockerfile'
    original = 'FROM alpine:3.20\nRUN apk add python3\n'
    df.write_text(original)
    assert inject_codex_runtime_into_dockerfile(df) is False
    assert df.read_text() == original


def test_codex_runtime_dockerfile_no_heredoc_and_valid_shim():
    assert '<<' not in _CODEX_RUNTIME_DOCKERFILE
    assert 'pipefail' not in _CODEX_RUNTIME_DOCKERFILE  # /bin/sh on Ubuntu is dash
    assert 'printf' in _CODEX_RUNTIME_DOCKERFILE
    assert '/opt/codex-shims/codex --version' in _CODEX_RUNTIME_DOCKERFILE


def test_rewrite_review_dockerfile_uses_fast_base(tmp_path: Path):
    df = tmp_path / 'Dockerfile'
    df.write_text('FROM ubuntu:24.04\nRUN apt-get update\n')
    rewrite_review_dockerfile_for_base(df, base_image=REVIEW_BASE_IMAGE)
    text = df.read_text()
    assert text.startswith(f'FROM {REVIEW_BASE_IMAGE}\n')
    assert 'COPY evidence /evidence' in text
    assert 'apt-get' not in text


def test_extract_harbor_images_finds_hb_hashes(tmp_path: Path):
    trial = tmp_path / 'trial'
    trial.mkdir()
    (trial / 'trial.log').write_text(
        'Skipping image OS validation for hb__fb94f2bb6764099d1162a4a54d00b441: docker inspect returned 1\n'
        'Also built hb__29b98edec2587c85cd4cf0c9fc8490ab:latest\n'
    )
    found = extract_harbor_images(trial)
    assert found == {
        'hb__fb94f2bb6764099d1162a4a54d00b441',
        'hb__29b98edec2587c85cd4cf0c9fc8490ab',
    }


def test_cleanup_task_docker_removes_hb_and_legacy_but_protects_active(monkeypatch):
    calls: list[list[str]] = []

    def fake_lines(args: list[str]) -> list[str]:
        if args[:3] == ['docker', 'ps', '--format']:
            return ['hb__active_worker:latest']
        if '--filter' in args and 'status=exited' in args:
            return [
                'c1 hb__target_task:latest',
                'c2 task_007374__old:latest',
                'c3 hb__other_task:latest',
            ]
        if args[:3] == ['docker', 'ps', '-a']:
            return ['hb__active_worker:latest', 'hb__other_task:latest']
        if args[:2] == ['docker', 'images']:
            return [
                f'{CODEX_RUNTIME_IMAGE}\tid_codex\t2026-11-29 10:00:00 +0000 UTC',
                f'{REVIEW_BASE_IMAGE}\tid_rev\t2026-11-29 10:00:00 +0000 UTC',
                'hb__active_worker:latest\tid_act\t2026-11-29 10:00:00 +0000 UTC',
                'hb__target_task:latest\tid_tgt\t2026-11-29 12:00:00 +0000 UTC',
                'hb__stale_old:latest\tid_stale\t2026-11-29 09:00:00 +0000 UTC',
                'task_007374__old:latest\tid_leg\t2026-11-29 12:00:00 +0000 UTC',
                'ubuntu:22.04\tid_ubu\t2026-11-01 00:00:00 +0000 UTC',
            ]
        return []

    def fake_run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(docker_opt, '_docker_lines', fake_lines)
    monkeypatch.setattr(docker_opt.subprocess, 'run', fake_run)

    stats = cleanup_task_docker(
        'task_007374',
        image_names={'hb__target_task', 'hb__active_worker'},
        sweep_stale_hb_minutes=15,
    )
    assert stats['removed_containers'] == 2
    assert stats['removed_images'] == 3
    removed_imgs = [c[-1] for c in calls if c[:2] == ['docker', 'rmi']]
    assert 'hb__target_task:latest' in removed_imgs
    assert 'hb__stale_old:latest' in removed_imgs
    assert 'task_007374__old:latest' in removed_imgs
    assert CODEX_RUNTIME_IMAGE not in removed_imgs
    assert REVIEW_BASE_IMAGE not in removed_imgs
    assert 'hb__active_worker:latest' not in removed_imgs
    assert 'ubuntu:22.04' not in removed_imgs


def test_cleanup_task_docker_reaps_compose_and_tmax_base_images(monkeypatch):
    calls: list[list[str]] = []

    def fake_lines(args: list[str]) -> list[str]:
        if args[:3] == ['docker', 'ps', '--format']:
            return ['staged-task__live1__env-main:latest']
        if args[:3] == ['docker', 'ps', '-a']:
            return ['staged-task__live1__env-main:latest']
        if args[:2] == ['docker', 'images']:
            return [
                f'{CODEX_RUNTIME_IMAGE}\tid_codex\t2026-11-29 10:00:00 +0000 UTC',
                'staged-task__live1__env-main:latest\tid_live\t2026-11-29 10:00:00 +0000 UTC',
                'staged-task__stale2__env-main:latest\tid_s2\t2026-11-29 09:00:00 +0000 UTC',
                'review-workspace__stale3__env-main:latest\tid_s3\t2026-11-29 09:00:00 +0000 UTC',
                'hamishi740/swerl-tmax-v3:abc123\tid_tm\t2026-01-01 00:00:00 +0000 UTC',
                'node:22-bookworm-slim\tid_node\t2026-01-01 00:00:00 +0000 UTC',
            ]
        return []

    def fake_run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(docker_opt, '_docker_lines', fake_lines)
    monkeypatch.setattr(docker_opt.subprocess, 'run', fake_run)

    stats = cleanup_task_docker('task_x', sweep_stale_hb_minutes=15)
    assert stats['removed_images'] == 3
    rmi_calls = [c for c in calls if c[:2] == ['docker', 'rmi']]
    assert ['docker', 'rmi', '-f', 'staged-task__stale2__env-main:latest'] in rmi_calls
    assert ['docker', 'rmi', '-f', 'review-workspace__stale3__env-main:latest'] in rmi_calls
    assert ['docker', 'rmi', 'hamishi740/swerl-tmax-v3:abc123'] in rmi_calls
    removed_imgs = [c[-1] for c in rmi_calls]
    assert 'staged-task__live1__env-main:latest' not in removed_imgs
    assert CODEX_RUNTIME_IMAGE not in removed_imgs
    assert 'node:22-bookworm-slim' not in removed_imgs


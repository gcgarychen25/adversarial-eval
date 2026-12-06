"""OpenAI-compatible endpoint config for Harbor (LiteLLM) and the cheating reviewer.

Alibaba Model Studio ``.../compatible-mode/v1`` speaks the same Chat Completions
protocol as OpenAI. Real OpenAI and other LiteLLM-compatible hosts work the same way:

  export OPENAI_API_KEY=...
  export OPENAI_BASE_URL=https://api.openai.com/v1   # or Alibaba compatible-mode URL

Optional local file (never commit): ``.env`` in the repo root with the same keys.
"""
from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BASE_URL = 'https://api.openai.com/v1'
DEFAULT_DAYTONA_API_URL = 'https://app.daytona.io/api'
DEFAULT_DAYTONA_MAX_STORAGE_MB = 10240
ENV_KEY_NAMES = ('OPENAI_API_KEY', 'ADVERSARIAL_API_KEY')
ENV_BASE_NAMES = ('OPENAI_BASE_URL', 'OPENAI_API_BASE')
DAYTONA_ENV_NAMES = (
    'DAYTONA_API_KEY',
    'DAYTONA_JWT_TOKEN',
    'DAYTONA_ORGANIZATION_ID',
    'DAYTONA_API_URL',
    'DAYTONA_TARGET',
)


@dataclass(frozen=True)
class OpenAICompatConfig:
    api_key: str | None
    base_url: str
    key_env: str
    source: str  # 'environ' | 'dotenv' | 'missing'


@dataclass(frozen=True)
class DaytonaEnvConfig:
    auth_mode: str  # 'api_key' | 'jwt' | 'missing'
    api_url: str
    target: str | None
    source: str  # 'environ' | 'dotenv' | 'missing'


def _parse_dotenv(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for line in path.read_text(errors='replace').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        # Allow shell-style ``export KEY=value`` lines people paste into .env.
        if line.startswith('export '):
            line = line[len('export '):].strip()
        key, _, val = line.partition('=')
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            out[key] = val
    return out


def load_dotenv(path: Path | None = None) -> dict[str, str]:
    """Load repo ``.env`` into os.environ only for keys that are currently unset."""
    path = path or (REPO_ROOT / '.env')
    loaded = _parse_dotenv(path)
    for key, val in loaded.items():
        if key not in os.environ or os.environ.get(key) == '':
            os.environ[key] = val
    return loaded


def resolve_openai_compat(
    *,
    base_url: str | None = None,
    key_env: str = 'OPENAI_API_KEY',
    load_env_file: bool = True,
) -> OpenAICompatConfig:
    source = 'environ'
    if load_env_file:
        before = {k: os.environ.get(k) for k in (*ENV_KEY_NAMES, *ENV_BASE_NAMES)}
        load_dotenv()
        if any(os.environ.get(k) != before.get(k) for k in before):
            source = 'dotenv'

    api_key = os.environ.get(key_env) or None
    used_key_env = key_env
    if not api_key:
        for name in ENV_KEY_NAMES:
            if os.environ.get(name):
                api_key = os.environ[name]
                used_key_env = name
                break

    resolved_base = (
        base_url
        or os.environ.get('OPENAI_BASE_URL')
        or os.environ.get('OPENAI_API_BASE')
        or DEFAULT_BASE_URL
    ).rstrip('/')

    if not api_key:
        source = 'missing'
    return OpenAICompatConfig(
        api_key=api_key,
        base_url=resolved_base,
        key_env=used_key_env,
        source=source,
    )


def apply_openai_compat(
    *,
    base_url: str | None = None,
    key_env: str = 'OPENAI_API_KEY',
    require_key: bool = True,
) -> OpenAICompatConfig:
    """Resolve config and mirror into env vars Harbor/LiteLLM commonly read."""
    cfg = resolve_openai_compat(base_url=base_url, key_env=key_env)
    os.environ['OPENAI_BASE_URL'] = cfg.base_url
    # LiteLLM / some Harbor agents also read OPENAI_API_BASE.
    os.environ['OPENAI_API_BASE'] = cfg.base_url
    if cfg.api_key:
        os.environ['OPENAI_API_KEY'] = cfg.api_key
        if cfg.key_env != 'OPENAI_API_KEY':
            os.environ[cfg.key_env] = cfg.api_key
    if require_key and not cfg.api_key:
        raise RuntimeError(
            'Missing API key. Export OPENAI_API_KEY (and optionally OPENAI_BASE_URL), '
            'or create a gitignored .env from .env.example. '
            'Alibaba Model Studio uses the OpenAI-compatible Chat Completions URL '
            '(.../compatible-mode/v1) with the same env vars.'
        )
    return cfg


def redact_config(cfg: OpenAICompatConfig) -> dict:
    """Safe summary for logs — never includes the key."""
    return {
        'base_url': cfg.base_url,
        'key_env': cfg.key_env,
        'key_present': bool(cfg.api_key),
        'source': cfg.source,
    }


def openai_compat_headers(
    api_key: str,
    *,
    base_url: str | None = None,
    session_id: str | None = None,
    user_agent: str = 'adversarial-eval/0.1',
) -> dict[str, str]:
    """HTTP headers for OpenAI-compatible Chat Completions.

    OpenCode Go rejects requests without ``x-opencode-session`` (and prefers a
    non-generic User-Agent). Other hosts ignore the extra header.
    """
    headers = {
        'Content-Type': 'application/json',
        'Authorization': f'Bearer {api_key}',
        'User-Agent': user_agent,
    }
    base = (base_url or os.environ.get('OPENAI_BASE_URL') or '').lower()
    if 'opencode.ai' in base:
        headers['x-opencode-session'] = session_id or f'adv-{uuid.uuid4().hex}'
    return headers


def resolve_daytona_env(*, load_env_file: bool = True) -> DaytonaEnvConfig:
    """Resolve Daytona credentials and endpoint from environment or repo ``.env``."""
    source = 'environ'
    if load_env_file:
        before = {k: os.environ.get(k) for k in DAYTONA_ENV_NAMES}
        load_dotenv()
        if any(os.environ.get(k) != before.get(k) for k in before):
            source = 'dotenv'

    has_api_key = bool(os.environ.get('DAYTONA_API_KEY'))
    has_jwt = bool(os.environ.get('DAYTONA_JWT_TOKEN') and os.environ.get('DAYTONA_ORGANIZATION_ID'))
    if has_api_key:
        auth_mode = 'api_key'
    elif has_jwt:
        auth_mode = 'jwt'
    else:
        auth_mode = 'missing'
        source = 'missing'

    api_url = (os.environ.get('DAYTONA_API_URL') or DEFAULT_DAYTONA_API_URL).rstrip('/')
    target = os.environ.get('DAYTONA_TARGET') or None
    return DaytonaEnvConfig(auth_mode=auth_mode, api_url=api_url, target=target, source=source)


def apply_daytona_env(*, require_auth: bool = True) -> DaytonaEnvConfig:
    """Ensure Daytona auth is loaded and fail fast before spawning sandboxes."""
    cfg = resolve_daytona_env(load_env_file=True)
    if require_auth and cfg.auth_mode == 'missing':
        raise RuntimeError(
            'Missing Daytona credentials. Add DAYTONA_API_KEY (and optionally DAYTONA_API_URL / '
            'DAYTONA_TARGET) to your gitignored .env or export them in your shell before running '
            'with --env daytona.'
        )
    return cfg


def redact_daytona_config(cfg: DaytonaEnvConfig) -> dict:
    """Safe Daytona summary for logs — never includes API keys or JWTs."""
    return {
        'auth_mode': cfg.auth_mode,
        'auth_present': cfg.auth_mode != 'missing',
        'api_url': cfg.api_url,
        'target': cfg.target,
        'source': cfg.source,
    }


def default_daytona_env_kwargs() -> dict[str, object]:
    """Safe Harbor ``--ek`` defaults for Daytona sandboxes.

    - ``auto_snapshot=False`` avoids exhausting org snapshot limits across many unique tasks.
    - ``auto_stop_interval_mins=15`` + ``auto_delete_interval_mins=0`` cleans up sandboxes
      automatically if the local orchestrator disconnects or crashes mid-run.
    """
    return {
        'auto_snapshot': False,
        'auto_stop_interval_mins': 15,
        'auto_delete_interval_mins': 0,
    }

"""Webapp-authored configuration loader.

Holds the settings the admin web app owns and persists across runs — network
knobs, auth secrets, the WebAuthn relying-party identity, and (migrated off
``.env`` in Step 3) the Telegram delivery secrets. Kept separate from
``config/default.json`` (committed, non-secret) because this file is written
from the UI and is gitignored.

``src/config/telegram.py`` also reads the Telegram fields here so the CLI and
webapp share one source of truth.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse, urlunparse

from src import password  # type: ignore[attr-defined]
from src.files.atomic_write import atomic_write_text
from src.files.paths import PROJECT_ROOT
from src.files.runtime_files import make_dirs
from src.remote_bind import remote_access_enabled

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "webapp_config.json"

DEFAULT_PORT = 8455
# The webapp child learns the bind it was started on here (the launcher sets it); a process
# started any other way reports it as unknown rather than guessing.
BIND_STATE_ENV = "WR_BIND_STATE"
BIND_STATE_UNKNOWN = "unknown"


@dataclass
class WebappConfig:
    """User-authored, persisted webapp settings."""

    enabled: bool = True
    port: int = DEFAULT_PORT
    # On unless the file turns it off; src/remote_bind.py decides what that means for the bind.
    remote_access: bool = True
    # hypercorn serves HTTP/2 over the certificate; uvicorn is the HTTP/1.1 fallback.
    server: str = "hypercorn"
    # Bearer token enforced when the request did NOT come from a loopback IP.
    # Empty string disables enforcement entirely.
    auth_token: str = ""
    # Optional password gate that hands the bearer token back to the browser
    # when typed correctly. Lets a fresh device bootstrap without a tokenised URL.
    auth_password: str = ""
    # Extra IPs / CIDRs allowed to reach passkey endpoints on top of loopback +
    # the Tailscale CGNAT range (100.64.0.0/10). Empty by default.
    tailnet_allowlist: list[str] = field(default_factory=list)
    # WebAuthn relying-party identity. rp_id is the bare tailnet hostname
    # (e.g. "pc.tailnet.ts.net"); origin is the full https origin the phone
    # connects to. Empty disables the passkey gate.
    webauthn_rp_id: str = ""
    webauthn_rp_name: str = "Family Radar"
    webauthn_origin: str = ""
    # Origin the phone opens, prefixed to the run links in Telegram messages.
    # Empty falls back to ``webauthn_origin`` (the same address the phone
    # already uses); both empty sends messages without a link.
    public_base_url: str = ""
    # Telegram delivery secrets.
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    # Per-sender voice-gender preference for summary read-aloud, keyed by
    # the normalized sender label (src.hub.speech_profile.normalize_sender) with a
    # value of "female" or "male". An unmapped sender falls back to
    # default_voice_gender. Never inferred from a name — explicit mappings only.
    sender_voice_genders: dict[str, str] = field(default_factory=dict)
    default_voice_gender: str = "female"


def load_webapp_config(path: Path | None = None) -> WebappConfig:
    """Load the webapp config, falling back to defaults if the file is missing."""
    target = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    if not target.exists():
        logger.info(
            f"📂 webapp_config not found at {target}, using defaults "
            f"(file is created when settings change)"
        )
        return WebappConfig()

    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning(f"⚠️  Could not read {target} ({exc}); falling back to defaults")
        return WebappConfig()

    cfg = WebappConfig(
        enabled=bool(raw.get("enabled", True)),
        port=int(raw.get("port", DEFAULT_PORT)),
        remote_access=remote_access_enabled(raw),
        server=str(raw.get("server", "hypercorn")),
        auth_token=str(raw.get("auth_token", "")),
        auth_password=str(raw.get("auth_password", "")),
        tailnet_allowlist=[str(p) for p in (raw.get("tailnet_allowlist") or [])],
        webauthn_rp_id=str(raw.get("webauthn_rp_id", "")),
        webauthn_rp_name=str(raw.get("webauthn_rp_name", "Family Radar")),
        webauthn_origin=str(raw.get("webauthn_origin", "")),
        public_base_url=str(raw.get("public_base_url", "")),
        telegram_bot_token=str(raw.get("telegram_bot_token", "")),
        telegram_chat_id=str(raw.get("telegram_chat_id", "")),
        sender_voice_genders={
            str(k).strip().lower(): str(v)
            for k, v in (raw.get("sender_voice_genders") or {}).items()
        },
        default_voice_gender=str(raw.get("default_voice_gender", "female")),
    )
    _validate(cfg)
    return cfg


def save_webapp_config(cfg: WebappConfig, path: Path | None = None) -> Path:
    """Atomically write the config back to disk."""
    target = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    make_dirs(target.parent)

    payload = {
        "enabled": cfg.enabled,
        "port": cfg.port,
        "remote_access": cfg.remote_access,
        "server": cfg.server,
        "auth_token": cfg.auth_token,
        "auth_password": cfg.auth_password,
        "tailnet_allowlist": cfg.tailnet_allowlist,
        "webauthn_rp_id": cfg.webauthn_rp_id,
        "webauthn_rp_name": cfg.webauthn_rp_name,
        "webauthn_origin": cfg.webauthn_origin,
        "public_base_url": cfg.public_base_url,
        "telegram_bot_token": cfg.telegram_bot_token,
        "telegram_chat_id": cfg.telegram_chat_id,
        "sender_voice_genders": cfg.sender_voice_genders,
        "default_voice_gender": cfg.default_voice_gender,
    }

    atomic_write_text(target, json.dumps(payload, indent=2))
    logger.info(f"💾 Saved webapp_config to {target}")
    return target


def update_webapp_config(**fields: Any) -> WebappConfig:
    """Read, patch, save — convenience for the API endpoint."""
    current = load_webapp_config()
    patched = replace(current, **fields)
    _validate(patched)
    save_webapp_config(patched)
    return patched


def sign_in_ready(cfg: WebappConfig) -> bool:
    """True when a remote caller can sign in: a password is set and so is the token it hands back.

    The bind rule opens the app to other devices only then; a password without its
    token would leave the sign-in answering 503 and the API open to a non-loopback caller.
    """
    return bool(cfg.auth_token) and password.is_configured(legacy=cfg.auth_password)


def started_bind_state() -> str:
    """The ``src/remote_bind.py`` state this process was started on, or ``unknown``."""
    return os.environ.get(BIND_STATE_ENV, "").strip() or BIND_STATE_UNKNOWN


def append_auth_token(url: str, token: str | None) -> str:
    """Return ``url`` with ``?token=<token>`` appended when ``token`` is set."""
    if not token:
        return url
    parsed = urlparse(url)
    existing = parsed.query
    extra = urlencode({"token": token})
    new_query = f"{existing}&{extra}" if existing else extra
    return urlunparse(parsed._replace(query=new_query))


_VALID_VOICE_GENDERS = {"female", "male"}


def _validate(cfg: WebappConfig) -> None:
    if not (1 <= cfg.port <= 65535):
        raise ValueError(f"port out of range: {cfg.port}")
    if cfg.server not in ("hypercorn", "uvicorn"):
        raise ValueError(f"invalid server: {cfg.server!r}")
    base = cfg.public_base_url.strip()
    if base and urlparse(base).scheme not in ("http", "https"):
        raise ValueError(f"public_base_url must start with http:// or https://: {base!r}")
    if cfg.default_voice_gender not in _VALID_VOICE_GENDERS:
        raise ValueError(f"invalid default_voice_gender: {cfg.default_voice_gender!r}")
    for sender, gender in cfg.sender_voice_genders.items():
        if gender not in _VALID_VOICE_GENDERS:
            raise ValueError(f"invalid voice gender for sender {sender!r}: {gender!r}")

"""Encryption for credentials stored in the database (Fernet / AES-128-CBC + HMAC).

Key source, in order: CONFIG_ENCRYPTION_KEY env var; otherwise (non-production only) a key file at
<DATA_DIR>/secrets/config.key created on first use. Production refuses to run without the env key.
Secrets are never returned by the API: only `credential_fields` and a short hint (last 4 characters).
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

log = logging.getLogger(__name__)
_fernet: Fernet | None = None


class SecretStoreError(RuntimeError):
    pass


def _key() -> bytes:
    from app.core.config import get_settings

    s = get_settings()
    env = os.environ.get("CONFIG_ENCRYPTION_KEY") or (s.config_encryption_key.get_secret_value()
                                                       if getattr(s, "config_encryption_key", None) else None)
    if env:
        return env.encode()
    if s.app_env == "production":
        raise SecretStoreError("CONFIG_ENCRYPTION_KEY must be set in production")
    path = Path(s.data_dir) / "secrets" / "config.key"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(Fernet.generate_key())
        log.warning("generated development encryption key at %s (set CONFIG_ENCRYPTION_KEY in production)", path)
    return path.read_bytes().strip()


def fernet() -> Fernet:
    global _fernet
    if _fernet is None:
        _fernet = Fernet(_key())
    return _fernet


def reset_cache() -> None:
    global _fernet
    _fernet = None


def encrypt(values: dict) -> str:
    return fernet().encrypt(json.dumps(values).encode()).decode()


def decrypt(token: str | None) -> dict:
    if not token:
        return {}
    try:
        return json.loads(fernet().decrypt(token.encode()))
    except InvalidToken as e:
        raise SecretStoreError("stored credentials cannot be decrypted with the current key") from e


def describe(token: str | None) -> dict:
    """Safe description for API responses (never the secret itself)."""
    try:
        vals = decrypt(token)
    except SecretStoreError:
        return {"credentials_set": False, "credential_fields": [], "credential_error": "undecryptable"}
    return {"credentials_set": bool(vals), "credential_fields": sorted(vals),
            "credential_hints": {k: ("…" + str(v)[-4:]) if v and len(str(v)) >= 8 else "set" for k, v in vals.items() if v}}

"""Admin-token authorization for mutating endpoints."""
from __future__ import annotations

import hmac

from fastapi import Header, HTTPException, status

from app.core.config import get_settings


def require_admin(x_admin_token: str | None = Header(default=None)) -> str:
    settings = get_settings()
    expected = settings.admin_api_token.get_secret_value() if settings.admin_api_token else None
    if not expected:
        if settings.app_env == "production":
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "ADMIN_API_TOKEN is not configured")
        return "dev-admin"  # development/test without a token: allowed, flagged in /api/health
    if not x_admin_token or not hmac.compare_digest(x_admin_token, expected):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid or missing X-Admin-Token")
    return "admin"

"""Token-based roles for mutating endpoints.

admin     ADMIN_API_TOKEN     configuration, credentials, risk changes, everything an operator can do
operator  OPERATOR_API_TOKEN  engine start/stop/pause/resume, kill switch, backtests, reports
viewer    (no token)          read-only

Without any token configured (development/test only) every caller is treated as a dev admin and
/api/health warns about it. In production mutating endpoints refuse to work until tokens are set.
"""
from __future__ import annotations

import hmac

from fastapi import Header, HTTPException, Request, status

from app.configuration.service import Principal
from app.core.config import get_settings

ORDER = {"viewer": 0, "operator": 1, "admin": 2}


def resolve_principal(token: str | None, ip: str | None) -> Principal:
    s = get_settings()
    admin = s.admin_api_token.get_secret_value() if s.admin_api_token else None
    oper = s.operator_api_token.get_secret_value() if s.operator_api_token else None
    if not admin and not oper:
        if s.app_env == "production":
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "ADMIN_API_TOKEN is not configured")
        return Principal("dev-admin", "admin", ip)
    if token and admin and hmac.compare_digest(token, admin):
        return Principal("admin", "admin", ip)
    if token and oper and hmac.compare_digest(token, oper):
        return Principal("operator", "operator", ip)
    if token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid X-Admin-Token")
    return Principal("anonymous", "viewer", ip)


def _dep(min_role: str):
    def dependency(request: Request, x_admin_token: str | None = Header(default=None)) -> Principal:
        p = resolve_principal(x_admin_token, request.client.host if request.client else None)
        if ORDER[p.role] < ORDER[min_role]:
            if p.role == "viewer":
                raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid or missing X-Admin-Token")
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"role '{p.role}' cannot do this (requires {min_role})")
        return p

    return dependency


require_admin = _dep("admin")
require_operator = _dep("operator")


def current_principal(request: Request, x_admin_token: str | None = Header(default=None)) -> Principal:
    try:
        return resolve_principal(x_admin_token, request.client.host if request.client else None)
    except HTTPException:
        return Principal("anonymous", "viewer", None)

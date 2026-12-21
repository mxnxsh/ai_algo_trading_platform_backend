"""Connection tests for market-data and news providers (dashboard "Test connection" + engine pre-flight)."""
from __future__ import annotations

import time
from pathlib import Path

import httpx

from app.market_data.dhan import API_BASE


async def test_market_data(provider_type: str, value: dict, creds: dict, transport=None) -> dict:
    t0 = time.perf_counter()

    def done(ok, detail, **extra):
        return {"ok": ok, "detail": detail, "latency_ms": round((time.perf_counter() - t0) * 1000, 1), **extra}

    if provider_type == "dhan":
        if not (creds.get("client_id") and creds.get("access_token")):
            return done(False, "client_id and access_token are required")
        try:
            # GET /v2/profile validates the token and returns account/data-plan details (DhanHQ-py auth.user_profile)
            async with httpx.AsyncClient(timeout=15, transport=transport) as c:
                r = await c.get(f"{API_BASE}/profile", headers={"access-token": creds["access_token"],
                                                               "dhanClientId": creds["client_id"],
                                                               "client-id": creds["client_id"],
                                                               "Accept": "application/json"})
            if r.status_code in (401, 403):
                return done(False, f"authentication failed ({r.status_code})")
            r.raise_for_status()
            body = r.json()
            safe = {k: body.get(k) for k in ("tokenValidity", "activeSegment", "dataPlan", "dataValidity") if k in body}
            return done(True, "authenticated", account=safe, is_real_data=True)
        except Exception as e:
            return done(False, f"{type(e).__name__}: {e}"[:300])
    if provider_type == "csv_replay":
        p = value.get("path")
        if not p:
            return done(False, "path is not set")
        path = Path(p)
        if not path.exists():
            return done(False, f"{p} does not exist")
        files = [path] if path.is_file() else sorted(path.glob("*.csv"))
        if not files:
            return done(False, "no CSV files found")
        return done(True, f"{len(files)} CSV file(s) readable", files=[f.name for f in files[:20]], is_real_data=True)
    if provider_type in ("mock", "synthetic_replay"):
        return done(True, "always available - SYNTHETIC data, not real market prices", is_real_data=False)
    return done(False, f"unknown provider type {provider_type}")


async def test_news(provider) -> dict:
    t0 = time.perf_counter()
    try:
        items = await provider.fetch(None)
        return {"ok": True, "detail": f"fetched {len(items)} item(s)", "items": len(items),
                "sample": [i.headline[:140] for i in items[:3]], "is_mock": provider.is_mock,
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1)}
    except Exception as e:
        return {"ok": False, "detail": f"{type(e).__name__}: {e}"[:300],
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1)}

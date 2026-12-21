"""Database-driven AI model router.

Models and providers come from `ai_models` / `ai_providers` (managed in the dashboard). Every call
is logged in `ai_usage_logs` with latency, token counts and errors. Calls use the model's timeout
and retry count and then walk its fallback chain. LLM output is only ever used for text
(summaries/explanations); no trading rule reads it.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx
from pydantic import BaseModel, ValidationError
from sqlalchemy import select

from app.configuration import secrets
from app.database.models import AIModel, AIProvider, AIUsageLog

log = logging.getLogger(__name__)


@dataclass
class ModelSpec:
    id: int
    name: str
    kind: str
    enabled: bool
    model_id: str
    temperature: float | None
    max_tokens: int
    timeout: float
    retries: int
    fallback: str | None
    provider_name: str
    provider_type: str
    provider_enabled: bool
    base_url: str | None
    credentials: dict


@dataclass
class LLMResult:
    ok: bool
    model: str | None
    data: dict | None = None
    text: str | None = None
    latency_ms: float | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    error: str | None = None
    attempts: int = 0
    fallback_chain: list[str] | None = None


class LLMRouter:
    def __init__(self, session_factory, transport: httpx.AsyncBaseTransport | None = None):
        self.sf = session_factory
        self.transport = transport  # injectable for tests

    # ------------------------------------------------------------------ lookup
    def spec(self, name: str) -> ModelSpec | None:
        with self.sf() as s:
            m = s.scalar(select(AIModel).where(AIModel.name == name))
            if m is None:
                return None
            p = s.get(AIProvider, m.provider_id)
            v, pv = m.value or {}, (p.value or {}) if p else {}
            try:
                creds = secrets.decrypt(p.credentials_encrypted) if p else {}
            except secrets.SecretStoreError:
                creds = {}
            from app.configuration.schemas import AI_PROVIDER_TYPES

            base = pv.get("base_url") or AI_PROVIDER_TYPES.get(p.provider_type, {}).get("default_base_url")
            return ModelSpec(m.id, m.name, m.kind, m.enabled, v.get("model_id", ""), v.get("temperature"),
                             int(v.get("max_tokens", 300)), float(v.get("timeout_seconds", 15)),
                             int(v.get("max_retries", 1)), v.get("fallback_model"), p.name, p.provider_type,
                             p.enabled, base, creds)

    def default_model(self, kind: str = "chat") -> str | None:
        with self.sf() as s:
            m = s.scalar(select(AIModel).where(AIModel.kind == kind, AIModel.is_default.is_(True),
                                               AIModel.enabled.is_(True)))
            return m.name if m else None

    # ------------------------------------------------------------------ calls
    def _client(self, timeout: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=timeout, transport=self.transport)

    async def _call(self, sp: ModelSpec, system: str, user: str, schema: type[BaseModel]) -> tuple[dict, int | None, int | None]:
        js = schema.model_json_schema()
        if sp.provider_type in ("openai", "openai_compatible"):
            if not sp.base_url:
                raise RuntimeError("provider base_url is not configured")
            headers = {}
            if sp.credentials.get("api_key"):
                headers["Authorization"] = f"Bearer {sp.credentials['api_key']}"
            elif sp.provider_type == "openai":
                raise PermissionError("OpenAI API key is not set")
            payload = {"model": sp.model_id, "max_tokens": sp.max_tokens,
                       "messages": [{"role": "system", "content": system + " Respond with JSON only."},
                                    {"role": "user", "content": user}]}
            if sp.temperature is not None:
                payload["temperature"] = sp.temperature
            if sp.provider_type == "openai":
                strict = dict(js)
                strict["additionalProperties"] = False
                payload["response_format"] = {"type": "json_schema", "json_schema": {
                    "name": schema.__name__.lower(), "schema": strict, "strict": True}}
            else:
                payload["response_format"] = {"type": "json_object"}
            async with self._client(sp.timeout) as c:
                r = await c.post(sp.base_url.rstrip("/") + "/chat/completions", json=payload, headers=headers)
                if r.status_code in (401, 403):
                    raise PermissionError(f"authentication failed ({r.status_code})")
                r.raise_for_status()
                body = r.json()
            usage = body.get("usage") or {}
            return (json.loads(body["choices"][0]["message"]["content"]), usage.get("prompt_tokens"),
                    usage.get("completion_tokens"))
        if sp.provider_type == "ollama":
            payload = {"model": sp.model_id, "stream": False, "format": js,
                       "options": {"temperature": sp.temperature or 0, "num_predict": sp.max_tokens},
                       "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
            async with self._client(sp.timeout) as c:
                r = await c.post((sp.base_url or "http://localhost:11434").rstrip("/") + "/api/chat", json=payload)
                r.raise_for_status()
                body = r.json()
            return json.loads(body["message"]["content"]), body.get("prompt_eval_count"), body.get("eval_count")
        raise RuntimeError(f"provider type {sp.provider_type} does not support chat completions")

    def _log(self, sp: ModelSpec | None, name: str, agent: str | None, purpose: str, ok: bool, latency: float | None,
             pt: int | None, ct: int | None, attempt: int, fallback_from: str | None, error: str | None) -> None:
        try:
            with self.sf() as s:
                s.add(AIUsageLog(ts=datetime.now(UTC).replace(tzinfo=None), model_id=sp.id if sp else None,
                                 model_name=name, agent=agent, purpose=purpose, success=ok, latency_ms=latency,
                                 prompt_tokens=pt, completion_tokens=ct, attempt=attempt, fallback_from=fallback_from,
                                 error=(error or "")[:1000] or None))
                if sp is not None:
                    m = s.get(AIModel, sp.id)
                    if m is not None:
                        m.last_latency_ms = latency
                        if ok:
                            m.last_success_at = datetime.now(UTC).replace(tzinfo=None)
                        else:
                            m.last_error = (error or "")[:1000]
                s.commit()
        except Exception:
            log.exception("ai usage log failed")

    async def complete_json(self, model: str | None, schema: type[BaseModel], system: str, user: str, *,
                            agent: str | None = None, purpose: str = "completion", allow_disabled: bool = False) -> LLMResult:
        name = model or self.default_model("chat")
        chain: list[str] = []
        fallback_from = None
        last_err = "no model configured"
        attempts_total = 0
        while name and name not in chain and len(chain) < 4:
            chain.append(name)
            sp = self.spec(name)
            if sp is None or (not allow_disabled and (not sp.enabled or not sp.provider_enabled)):
                last_err = f"model {name} is {'missing' if sp is None else 'disabled'}"
                self._log(sp, name, agent, purpose, False, None, None, None, 0, fallback_from, last_err)
                fallback_from, name = name, (sp.fallback if sp else None)
                continue
            for attempt in range(1, sp.retries + 2):
                attempts_total += 1
                t0 = time.perf_counter()
                try:
                    data, pt, ct = await self._call(sp, system, user, schema)
                    parsed = schema.model_validate(data).model_dump()
                    lat = round((time.perf_counter() - t0) * 1000, 1)
                    self._log(sp, name, agent, purpose, True, lat, pt, ct, attempt, fallback_from, None)
                    return LLMResult(True, name, parsed, None, lat, pt, ct, None, attempts_total, chain)
                except (httpx.HTTPError, PermissionError, RuntimeError, ValidationError, KeyError, ValueError,
                        json.JSONDecodeError) as e:
                    lat = round((time.perf_counter() - t0) * 1000, 1)
                    last_err = f"{type(e).__name__}: {e}"[:500]
                    self._log(sp, name, agent, purpose, False, lat, None, None, attempt, fallback_from, last_err)
                    if isinstance(e, PermissionError):
                        break  # retrying will not fix credentials
            fallback_from, name = name, sp.fallback
        return LLMResult(False, None, error=last_err, attempts=attempts_total, fallback_chain=chain)

    async def test_model(self, name: str) -> LLMResult:
        sp = self.spec(name)
        if sp is None:
            return LLMResult(False, name, error="model not found")
        if sp.kind == "sentiment":
            t0 = time.perf_counter()
            try:
                from app.news.sentiment import SentimentAnalyzer

                a = SentimentAnalyzer(use_finbert=True, model_id=sp.model_id)
                if a.finbert_error:
                    raise RuntimeError(f"model unavailable: {a.finbert_error} (install requirements-ml.txt)")
                res = a.analyze("Company reports record quarterly profit")
                lat = round((time.perf_counter() - t0) * 1000, 1)
                self._log(sp, name, None, "connectivity_test", True, lat, None, None, 1, None, None)
                return LLMResult(True, name, {"label": res.label, "confidence": res.confidence}, latency_ms=lat)
            except Exception as e:
                lat = round((time.perf_counter() - t0) * 1000, 1)
                self._log(sp, name, None, "connectivity_test", False, lat, None, None, 1, None, str(e))
                return LLMResult(False, name, error=str(e)[:500], latency_ms=lat)

        class Ping(BaseModel):
            ok: bool
            note: str

        sp_nofb = ModelSpec(**{**sp.__dict__, "fallback": None})
        orig = self.spec
        self.spec = lambda n: sp_nofb if n == name else orig(n)  # test this model only, no fallback
        try:
            return await self.complete_json(name, Ping, "Connectivity test.", 'Reply {"ok": true, "note": "pong"}.',
                                            purpose="connectivity_test", allow_disabled=True)
        finally:
            self.spec = orig

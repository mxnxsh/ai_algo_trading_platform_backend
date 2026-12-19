"""Optional LLM for human-readable summaries only. Never consulted by trading rules.

Supports OpenAI (chat completions with JSON-schema structured output) and Ollama (/api/chat with a
JSON schema `format`). Any failure returns None; callers fall back to deterministic text.
"""
from __future__ import annotations

import json
import logging

import httpx
from pydantic import BaseModel, Field, ValidationError

log = logging.getLogger(__name__)


class NewsSummary(BaseModel):
    summary: str = Field(max_length=600)
    key_risk: str = Field(max_length=200)


class LLMProvider:
    name = "none"

    async def summarize_news(self, headline: str, body: str | None, symbol: str | None) -> NewsSummary | None:
        return None


SYSTEM = ("You summarise Indian equity market news for a risk filter. Be factual, do not speculate, do not "
          "give trading advice. Return JSON only.")


def _prompt(headline, body, symbol):
    return f"Stock: {symbol or 'market-wide'}\nHeadline: {headline}\nBody: {(body or '')[:1500]}"


class OpenAIProvider(LLMProvider):
    name = "openai"

    def __init__(self, api_key: str, model: str, timeout: float):
        self.api_key, self.model, self.timeout = api_key, model, timeout

    async def summarize_news(self, headline, body, symbol):
        schema = NewsSummary.model_json_schema()
        schema["additionalProperties"] = False
        payload = {"model": self.model, "temperature": 0,
                   "messages": [{"role": "system", "content": SYSTEM},
                                {"role": "user", "content": _prompt(headline, body, symbol)}],
                   "response_format": {"type": "json_schema",
                                       "json_schema": {"name": "news_summary", "schema": schema, "strict": True}}}
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as c:
                r = await c.post("https://api.openai.com/v1/chat/completions", json=payload,
                                 headers={"Authorization": f"Bearer {self.api_key}"})
                r.raise_for_status()
                return NewsSummary.model_validate_json(r.json()["choices"][0]["message"]["content"])
        except (httpx.HTTPError, KeyError, ValidationError, json.JSONDecodeError) as e:
            log.warning("openai summary failed: %s", type(e).__name__)
            return None


class OllamaProvider(LLMProvider):
    name = "ollama"

    def __init__(self, base_url: str, model: str, timeout: float):
        self.base_url, self.model, self.timeout = base_url.rstrip("/"), model, timeout

    async def summarize_news(self, headline, body, symbol):
        payload = {"model": self.model, "stream": False, "format": NewsSummary.model_json_schema(),
                   "options": {"temperature": 0},
                   "messages": [{"role": "system", "content": SYSTEM},
                                {"role": "user", "content": _prompt(headline, body, symbol)}]}
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as c:
                r = await c.post(f"{self.base_url}/api/chat", json=payload)
                r.raise_for_status()
                return NewsSummary.model_validate_json(r.json()["message"]["content"])
        except (httpx.HTTPError, KeyError, ValidationError, json.JSONDecodeError) as e:
            log.warning("ollama summary failed: %s", type(e).__name__)
            return None


def build_llm(settings) -> LLMProvider:
    if settings.llm_provider == "openai" and settings.openai_api_key:
        return OpenAIProvider(settings.openai_api_key.get_secret_value(), settings.openai_model,
                              settings.llm_timeout_seconds)
    if settings.llm_provider == "ollama":
        return OllamaProvider(settings.ollama_base_url, settings.ollama_model, settings.llm_timeout_seconds)
    return LLMProvider()

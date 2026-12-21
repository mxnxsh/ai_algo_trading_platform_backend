"""Environment-level settings: infrastructure, bootstrap secrets and execution-mode safety.

Everything that is a trading/agent/model/provider/universe setting lives in MySQL and is managed
from the dashboard (app.configuration). The trading-related values below are only used to SEED an
empty database on first start. Execution mode is NOT configurable: paper only.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[3]


class LiveTradingNotSupportedError(RuntimeError):
    """Raised when anything tries to enable live trading in this release."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(str(REPO_ROOT / ".env"), ".env"), env_file_encoding="utf-8", extra="ignore"
    )

    app_env: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"
    data_dir: Path = REPO_ROOT / "data"

    # --- Execution mode (paper only) ---
    paper_trading_enabled: bool = True
    live_trading_enabled: bool = False

    # --- Infrastructure ---
    database_url: str = Field(default="sqlite:///" + str(REPO_ROOT / "data" / "dev.sqlite3"))
    redis_url: str | None = None
    cors_origins: Annotated[list[str], NoDecode] = ["http://localhost:5173", "http://localhost:8080"]

    # --- Security ---
    admin_api_token: SecretStr | None = None        # role admin: configuration, credentials, everything
    operator_api_token: SecretStr | None = None     # role operator: engine start/stop/pause, backtests, reports
    config_encryption_key: SecretStr | None = None  # Fernet key for credentials stored in MySQL (required in production)

    # --- Market data ---
    market_data_mode: Literal["mock", "csv_replay", "dhan"] = "mock"
    dhan_client_id: SecretStr | None = None
    dhan_access_token: SecretStr | None = None
    dhan_ltt_is_ist_epoch: bool = True  # Dhan feed LTT epoch is IST-based; verify against your account
    csv_replay_speed: float = 60.0  # replay seconds per wall-clock second
    csv_replay_path: Path | None = None
    mock_seed: int = 42

    # --- News ---
    news_providers: Annotated[list[str], NoDecode] = ["nse_rss"]  # nse_rss, marketaux, mock
    marketaux_api_token: SecretStr | None = None
    news_poll_seconds: int = 60
    finbert_enabled: bool = True  # used only if transformers+torch are installed

    # --- LLM (optional) ---
    llm_provider: Literal["none", "openai", "ollama"] = "none"
    openai_api_key: SecretStr | None = None
    openai_model: str = "gpt-4o-mini"
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "llama3.1"
    llm_timeout_seconds: float = 15.0

    # --- Agents ---
    agent_timeout_seconds: float = 5.0
    news_agent_timeout_seconds: float = 8.0
    agent_max_retries: int = 2

    # --- Engine ---
    engine_autostart: bool = False

    @field_validator("cors_origins", "news_providers", mode="before")
    @classmethod
    def _split_csv(cls, v):
        if isinstance(v, str):
            s = v.strip()
            if s.startswith("["):
                import json

                return json.loads(s)
            return [p.strip() for p in s.split(",") if p.strip()]
        return v

    @model_validator(mode="after")
    def _enforce_paper_only(self) -> "Settings":
        if self.live_trading_enabled:
            raise LiveTradingNotSupportedError(
                "LIVE_TRADING_ENABLED=true is not supported. This release is paper-trading only."
            )
        if not self.paper_trading_enabled:
            raise LiveTradingNotSupportedError("PAPER_TRADING_ENABLED must be true in this release.")
        return self

    @property
    def execution_mode(self) -> str:
        return "PAPER"

    @property
    def dhan_configured(self) -> bool:
        return bool(self.dhan_client_id and self.dhan_access_token)


@lru_cache
def get_settings() -> Settings:
    return Settings()

"""Idempotent first-start seed of reference data and every configuration domain.

Environment variables are used ONLY here, to bootstrap configuration on an empty database
(credentials are encrypted on the way in). After that, MySQL is the source of truth and the
dashboard is the way to change things.

Dhan security IDs are not hardcoded; fill them from the Provider Management page
("Sync instrument master") or scripts/sync_dhan_instruments.py.
"""
from __future__ import annotations

import csv
import logging
from datetime import date
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.configuration import secrets
from app.configuration.schemas import (
    AGENT_LABELS,
    MARKET_DATA_TYPES,
    NEWS_TYPES,
    SYSTEM_SCHEMAS,
    TRADING_MODE_SCHEMAS,
    AIModelSettings,
    AIProviderSettings,
    RiskSettings,
    UniverseValue,
    agent_schema,
)
from app.database.models import (
    AgentConfig,
    AIModel,
    AIProvider,
    ConfigurationAuditLog,
    ConfigurationVersion,
    MarketDataProviderConfig,
    NewsProviderConfig,
    RiskConfig,
    Stock,
    Strategy,
    StrategyConfig,
    SystemConfig,
    TradingModeConfig,
    TradingUniverse,
)

log = logging.getLogger(__name__)

SEED_STOCKS: list[dict] = [
    {"symbol": "NIFTY50", "name": "Nifty 50 Index", "sector": "INDEX", "is_index": True,
     "dhan_segment": "IDX_I", "intraday_short_allowed": False, "aliases": ["nifty", "nifty 50"]},
    {"symbol": "RELIANCE", "name": "Reliance Industries Ltd", "sector": "Energy", "aliases": ["reliance industries", "ril"]},
    {"symbol": "HDFCBANK", "name": "HDFC Bank Ltd", "sector": "Financials", "aliases": ["hdfc bank"]},
    {"symbol": "ICICIBANK", "name": "ICICI Bank Ltd", "sector": "Financials", "aliases": ["icici bank"]},
    {"symbol": "INFY", "name": "Infosys Ltd", "sector": "IT", "aliases": ["infosys"]},
    {"symbol": "TCS", "name": "Tata Consultancy Services Ltd", "sector": "IT", "aliases": ["tata consultancy", "tcs"]},
    {"symbol": "SBIN", "name": "State Bank of India", "sector": "Financials", "aliases": ["state bank of india", "sbi"]},
    {"symbol": "AXISBANK", "name": "Axis Bank Ltd", "sector": "Financials", "aliases": ["axis bank"]},
    {"symbol": "KOTAKBANK", "name": "Kotak Mahindra Bank Ltd", "sector": "Financials", "aliases": ["kotak mahindra bank", "kotak bank"]},
    {"symbol": "LT", "name": "Larsen & Toubro Ltd", "sector": "Industrials", "aliases": ["larsen & toubro", "larsen and toubro", "l&t"]},
    {"symbol": "ITC", "name": "ITC Ltd", "sector": "FMCG", "aliases": ["itc limited", "itc ltd"]},
    {"symbol": "BHARTIARTL", "name": "Bharti Airtel Ltd", "sector": "Telecom", "aliases": ["bharti airtel", "airtel"]},
    {"symbol": "HINDUNILVR", "name": "Hindustan Unilever Ltd", "sector": "FMCG", "aliases": ["hindustan unilever", "hul"]},
    {"symbol": "BAJFINANCE", "name": "Bajaj Finance Ltd", "sector": "Financials", "aliases": ["bajaj finance"]},
    {"symbol": "MARUTI", "name": "Maruti Suzuki India Ltd", "sector": "Auto", "aliases": ["maruti suzuki", "maruti"]},
    {"symbol": "TATASTEEL", "name": "Tata Steel Ltd", "sector": "Metals", "aliases": ["tata steel"]},
]
CORE_WATCHLIST = [s["symbol"] for s in SEED_STOCKS if s["symbol"] != "NIFTY50"]
INDEX_FILES = {"NIFTY50": ("ind_nifty50list.csv", "Nifty 50 constituents"),
               "NIFTY_NEXT50": ("ind_niftynext50list.csv", "Nifty Next 50 constituents")}
INDEX_SOURCE = "https://www.niftyindices.com/IndexConstituent/{file} (official NSE Indices list)"


def _record(s: Session, domain: str, name: str, value: dict, enabled: bool = True) -> None:
    s.add(ConfigurationVersion(domain=domain, name=name, version=1, value=value, enabled=enabled,
                               change_note="initial seed", created_by="system"))
    from datetime import UTC, datetime

    s.add(ConfigurationAuditLog(ts=datetime.now(UTC).replace(tzinfo=None), actor="system", role="admin",
                                action="SEED", domain=domain, name=name, to_version=1, outcome="APPLIED",
                                note="initial seed"))


def _rules(cls) -> dict:
    return {"json_schema": cls.model_json_schema()}


def _ensure(s: Session, model, domain: str, name: str, value: dict, schema, enabled: bool = True, **kw):
    row = s.scalar(select(model).where(model.name == name))
    if row is not None:
        return row
    clean = schema.model_validate(value).model_dump(mode="json")
    row = model(name=name, value=clean, version=1, enabled=enabled, validation_rules=_rules(schema), **kw)
    s.add(row)
    s.flush()
    _record(s, domain, name, clean, enabled)
    return row


def _read_index_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8-sig") as fh:
        return [r for r in csv.DictReader(fh) if r.get("Symbol")]


def _calendar_seed(data_dir: Path) -> dict:
    p = data_dir / "calendar" / "nse_holidays.csv"
    holidays, years = [], set()
    if p.exists():
        with p.open(newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                d = date.fromisoformat(r["date"].strip())
                years.add(d.year)
                holidays.append({"date": d.isoformat(), "kind": r["kind"].strip(), "description": r["description"],
                                 "open_time": r.get("open_time") or None, "close_time": r.get("close_time") or None,
                                 "source": r.get("source", "")})
    return {"confirmed_years": sorted(years), "holidays": holidays}


def seed(session: Session) -> None:
    from app.core.config import get_settings
    from app.strategies.registry import STRATEGY_TYPES, default_params

    st = get_settings()
    s = session
    data_dir = Path(st.data_dir)

    # ---- reference stocks (core list + official Nifty 50 / Next 50 constituents)
    for x in SEED_STOCKS:
        if s.scalar(select(Stock).where(Stock.symbol == x["symbol"])) is None:
            s.add(Stock(**x))
    s.flush()
    index_members: dict[str, list[str]] = {}
    for uname, (fname, _) in INDEX_FILES.items():
        rows = _read_index_csv(data_dir / "universe" / fname)
        index_members[uname] = [r["Symbol"].strip().upper() for r in rows]
        for r in rows:
            sym = r["Symbol"].strip().upper()
            if s.scalar(select(Stock).where(Stock.symbol == sym)) is None:
                name = r["Company Name"].strip()
                alias = name.lower().replace(" ltd.", "").replace(" limited", "").replace(" ltd", "").strip()
                s.add(Stock(symbol=sym, name=name, sector=r.get("Industry"), isin=r.get("ISIN Code"), aliases=[alias]))
    s.flush()

    # ---- strategies
    for code, cls in STRATEGY_TYPES.items():
        obj = s.scalar(select(Strategy).where(Strategy.code == code))
        if obj is None:
            obj = Strategy(code=code, name=cls.label, strategy_type=code, description=cls.description,
                           enabled=(code == "VWAP_PULLBACK"), experimental=cls.experimental, version=1,
                           validation_rules=_rules(cls.params_model))
            s.add(obj)
            s.flush()
            params = default_params(code)
            s.add(StrategyConfig(strategy_id=obj.id, version=1, params=params, is_active=True,
                                 change_note="initial defaults"))
            _record(s, "strategy", code, params)

    # ---- system
    for name, cls in SYSTEM_SCHEMAS.items():
        value = {}
        if name == "market_calendar":
            value = _calendar_seed(data_dir)
        if name == "logging":
            value = {"level": st.log_level.upper() if st.log_level.upper() in ("DEBUG", "INFO", "WARNING", "ERROR") else "INFO"}
        if name == "agent_execution":
            value = {"default_timeout_seconds": st.agent_timeout_seconds, "default_max_retries": st.agent_max_retries}
        _ensure(s, SystemConfig, "system", name, value, cls)

    # ---- trading modes and risk
    _ensure(s, TradingModeConfig, "trading_mode", "paper", {}, TRADING_MODE_SCHEMAS["paper"])
    _ensure(s, TradingModeConfig, "trading_mode", "backtesting", {}, TRADING_MODE_SCHEMAS["backtesting"])
    _ensure(s, TradingModeConfig, "trading_mode", "live", {}, TRADING_MODE_SCHEMAS["live"], enabled=False,
            description="Not available in this release")
    _ensure(s, RiskConfig, "risk", "default", {}, RiskSettings)

    # ---- AI providers and models
    openai_key = st.openai_api_key.get_secret_value() if st.openai_api_key else None
    _ensure(s, AIProvider, "ai_provider", "openai", {"base_url": "https://api.openai.com/v1"}, AIProviderSettings,
            enabled=bool(openai_key), provider_type="openai",
            credentials_encrypted=secrets.encrypt({"api_key": openai_key}) if openai_key else None)
    _ensure(s, AIProvider, "ai_provider", "ollama-local", {"base_url": st.ollama_base_url}, AIProviderSettings,
            enabled=st.llm_provider == "ollama", provider_type="ollama")
    _ensure(s, AIProvider, "ai_provider", "huggingface-local", {}, AIProviderSettings, enabled=True,
            provider_type="huggingface_local")
    s.flush()

    def pid(n):
        return s.scalar(select(AIProvider.id).where(AIProvider.name == n))

    _ensure(s, AIModel, "ai_model", "gpt-4o-mini", {"model_id": st.openai_model}, AIModelSettings,
            enabled=bool(openai_key), provider_id=pid("openai"), kind="chat",
            is_default=st.llm_provider == "openai" and bool(openai_key))
    _ensure(s, AIModel, "ai_model", "ollama-llama3", {"model_id": st.ollama_model}, AIModelSettings,
            enabled=st.llm_provider == "ollama", provider_id=pid("ollama-local"), kind="chat",
            is_default=st.llm_provider == "ollama")
    _ensure(s, AIModel, "ai_model", "finbert", {"model_id": "ProsusAI/finbert", "temperature": None, "timeout_seconds": 30},
            AIModelSettings, enabled=st.finbert_enabled, provider_id=pid("huggingface-local"), kind="sentiment",
            is_default=True)

    # ---- agents
    default_chat = {"openai": "gpt-4o-mini", "ollama": "ollama-llama3"}.get(st.llm_provider)
    for name in AGENT_LABELS:
        val: dict = {"timeout_seconds": st.news_agent_timeout_seconds if name == "news" else st.agent_timeout_seconds,
                     "max_retries": st.agent_max_retries}
        if name == "news" and default_chat:
            val["model"] = default_chat
        _ensure(s, AgentConfig, "agent", name, val, agent_schema(name), description=AGENT_LABELS[name])

    # ---- market data providers (credentials from env are encrypted into the DB once)
    dhan_creds = None
    if st.dhan_client_id and st.dhan_access_token:
        dhan_creds = {"client_id": st.dhan_client_id.get_secret_value(),
                      "access_token": st.dhan_access_token.get_secret_value()}
    mode = st.market_data_mode
    for name, ptype, val, enabled in [
        ("dhan", "dhan", {"role": "primary" if mode == "dhan" else "standby", "ltt_is_ist_epoch": st.dhan_ltt_is_ist_epoch},
         bool(dhan_creds)),
        ("mock", "mock", {"role": "primary" if mode == "mock" else "standby", "seed": st.mock_seed}, True),
        ("synthetic-replay", "synthetic_replay", {"seed": st.mock_seed, "speed": st.csv_replay_speed}, True),
        ("csv-replay", "csv_replay", {"role": "primary" if mode == "csv_replay" else "standby",
                                       "path": str(st.csv_replay_path) if st.csv_replay_path else None,
                                       "speed": st.csv_replay_speed}, True),
    ]:
        _ensure(s, MarketDataProviderConfig, "market_data_provider", name, val, MARKET_DATA_TYPES[ptype]["schema"],
                enabled=enabled, provider_type=ptype,
                credentials_encrypted=secrets.encrypt(dhan_creds) if (ptype == "dhan" and dhan_creds) else None)

    # ---- news providers
    from app.news.providers import BSE_FEEDS, NSE_FEEDS

    wanted = set(st.news_providers)
    mtok = st.marketaux_api_token.get_secret_value() if st.marketaux_api_token else None
    first_real = next((n for n in ("nse_rss", "marketaux", "bse_rss") if n in wanted), None)
    for name, ptype, val in [
        ("nse-announcements", "nse_rss", {"feeds": NSE_FEEDS, "poll_seconds": st.news_poll_seconds}),
        ("bse-announcements", "bse_rss", {"feeds": BSE_FEEDS, "poll_seconds": max(60, st.news_poll_seconds)}),
        ("marketaux", "marketaux", {}),
        ("mock-news", "mock", {"poll_seconds": max(5, min(st.news_poll_seconds, 3600))}),
    ]:
        role = "primary" if ptype == first_real else "supplementary"
        enabled = ptype in wanted and (ptype != "marketaux" or bool(mtok))
        _ensure(s, NewsProviderConfig, "news_provider", name, {**val, "role": role}, NEWS_TYPES[ptype]["schema"],
                enabled=enabled, provider_type=ptype,
                credentials_encrypted=secrets.encrypt({"api_token": mtok}) if (ptype == "marketaux" and mtok) else None)

    # ---- trading universe
    has_active = s.scalar(select(TradingUniverse).where(TradingUniverse.is_active.is_(True))) is not None
    _ensure(s, TradingUniverse, "universe", "CORE15", {"symbols": CORE_WATCHLIST, "source": "default watchlist"},
            UniverseValue, kind="custom", is_active=not has_active, description="Default liquid large-cap watchlist")
    for uname, (fname, label) in INDEX_FILES.items():
        syms = index_members.get(uname) or []
        _ensure(s, TradingUniverse, "universe", uname, {"symbols": syms, "source": INDEX_SOURCE.format(file=fname)},
                UniverseValue, kind="index", is_active=False, description=label, enabled=bool(syms))
    s.flush()

"""Centralised configuration management.

Every write goes through the same pipeline:
  schema validation -> hard safety limits -> dependency checks -> impact assessment
  (confirmation required for high-impact changes) -> optimistic-concurrency check ->
  persist new value + version -> configuration_versions row -> configuration_audit_logs row.
Rejected attempts are audited too. Secrets are stored encrypted and never returned.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select, update

from app.configuration import secrets
from app.configuration.hard_limits import (
    CONFIDENCE_AGENTS,
    HARD_LIMITS,
    LLM_CAPABLE_AGENTS,
    MANDATORY_AGENTS,
    hard_limit_violations,
)
from app.configuration.schemas import (
    AGENT_LABELS,
    AI_PROVIDER_TYPES,
    MARKET_DATA_TYPES,
    MAX_ACTIVE_SYMBOLS,
    NEWS_TYPES,
    RISK_INCREASE_IF_ENABLED,
    RISK_INCREASE_IF_HIGHER,
    RISK_INCREASE_IF_LOWER,
    SYSTEM_SCHEMAS,
    TRADING_MODE_SCHEMAS,
    AIModelSettings,
    AIProviderSettings,
    RiskSettings,
    UniverseValue,
    agent_schema,
)
from app.core.clock import as_db
from app.database.models import (
    AgentConfig,
    AIModel,
    AIProvider,
    ConfigurationAuditLog,
    ConfigurationVersion,
    MarketDataProviderConfig,
    NewsProviderConfig,
    RiskConfig,
    RiskEvent,
    Strategy,
    StrategyConfig,
    SystemConfig,
    TradingModeConfig,
    TradingUniverse,
    ValidationProgram,
)
from app.strategies.registry import STRATEGY_TYPES, strategy_class

log = logging.getLogger(__name__)


@dataclass
class Principal:
    name: str
    role: str            # admin | operator | viewer
    ip: str | None = None


SYSTEM_PRINCIPAL = Principal("system", "admin")


class ConfigError(Exception):
    def __init__(self, status: int, code: str, message: str, details: Any = None):
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, details

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "details": self.details}


@dataclass
class Domain:
    key: str
    label: str
    model: Any
    creatable: bool = False
    deletable: bool = False
    has_credentials: bool = False
    session_protected: bool = False        # changes reach a running session only via safe transition
    credential_fields: Callable[[Any], list[str]] = lambda row: []
    types: dict = field(default_factory=dict)


DOMAINS: dict[str, Domain] = {
    "system": Domain("system", "System settings", SystemConfig, has_credentials=True,
                     credential_fields=lambda r: ["webhook_url"] if r.name == "notifications" else []),
    "trading_mode": Domain("trading_mode", "Trading modes", TradingModeConfig, session_protected=True),
    "risk": Domain("risk", "Risk management", RiskConfig, session_protected=True),
    "agent": Domain("agent", "AI agents", AgentConfig, session_protected=True),
    "ai_provider": Domain("ai_provider", "AI providers", AIProvider, creatable=True, deletable=True, has_credentials=True,
                          credential_fields=lambda r: AI_PROVIDER_TYPES[r.provider_type]["credentials"],
                          types=AI_PROVIDER_TYPES),
    "ai_model": Domain("ai_model", "AI models", AIModel, creatable=True, deletable=True),
    "market_data_provider": Domain("market_data_provider", "Market data providers", MarketDataProviderConfig,
                                   creatable=True, deletable=True, has_credentials=True, session_protected=True,
                                   credential_fields=lambda r: MARKET_DATA_TYPES[r.provider_type]["credentials"],
                                   types=MARKET_DATA_TYPES),
    "news_provider": Domain("news_provider", "News providers", NewsProviderConfig, creatable=True, deletable=True,
                            has_credentials=True, credential_fields=lambda r: NEWS_TYPES[r.provider_type]["credentials"],
                            types=NEWS_TYPES),
    "universe": Domain("universe", "Trading universe", TradingUniverse, creatable=True, deletable=True,
                       session_protected=True),
    "strategy": Domain("strategy", "Strategies", Strategy, creatable=True, session_protected=True),
}
SESSION_PROTECTED_SYSTEM = {"session", "data_freshness"}


def _now() -> datetime:
    return as_db(datetime.now(UTC))


def _iso(dt: datetime | None) -> str | None:
    return dt.replace(tzinfo=UTC).isoformat() if dt else None


def _err_list(e: ValidationError) -> list[dict]:
    return [{"loc": ".".join(str(x) for x in er["loc"]), "msg": er["msg"]} for er in e.errors()]


class ConfigService:
    def __init__(self, session_factory, engine_state: Callable[[], dict] | None = None):
        self.sf = session_factory
        self.engine_state = engine_state or (lambda: {"state": "STOPPED"})
        self.listeners: list[Callable[[str, str], None]] = []

    # ------------------------------------------------------------------ helpers
    def domain(self, key: str) -> Domain:
        if key not in DOMAINS:
            raise ConfigError(404, "UNKNOWN_DOMAIN", f"unknown configuration domain '{key}'")
        return DOMAINS[key]

    def _row(self, s, d: Domain, name: str):
        col = d.model.code if d.key == "strategy" else d.model.name
        row = s.scalar(select(d.model).where(col == name))
        if row is None:
            raise ConfigError(404, "NOT_FOUND", f"{d.key} '{name}' not found")
        return row

    def schema_class(self, d: Domain, row=None, name: str | None = None, type_: str | None = None) -> type[BaseModel]:
        name = name or (getattr(row, "code", None) if d.key == "strategy" else getattr(row, "name", None))
        if d.key == "system":
            if name not in SYSTEM_SCHEMAS:
                raise ConfigError(404, "NOT_FOUND", f"system config '{name}' not found")
            return SYSTEM_SCHEMAS[name]
        if d.key == "trading_mode":
            if name not in TRADING_MODE_SCHEMAS:
                raise ConfigError(404, "NOT_FOUND", f"trading mode '{name}' not found")
            return TRADING_MODE_SCHEMAS[name]
        if d.key == "risk":
            return RiskSettings
        if d.key == "agent":
            if name not in AGENT_LABELS:
                raise ConfigError(404, "NOT_FOUND", f"agent '{name}' not found")
            return agent_schema(name)
        if d.key == "ai_provider":
            return AIProviderSettings
        if d.key == "ai_model":
            return AIModelSettings
        if d.key in ("market_data_provider", "news_provider"):
            t = type_ or row.provider_type
            if t not in d.types:
                raise ConfigError(422, "UNKNOWN_TYPE", f"unknown provider type '{t}'")
            return d.types[t]["schema"]
        if d.key == "universe":
            return UniverseValue
        if d.key == "strategy":
            t = type_ or row.strategy_type
            return strategy_class(t).params_model
        raise ConfigError(404, "UNKNOWN_DOMAIN", d.key)

    def _value(self, s, d: Domain, row) -> dict:
        if d.key == "strategy":
            cfg = s.scalar(select(StrategyConfig).where(StrategyConfig.strategy_id == row.id,
                                                        StrategyConfig.version == row.version))
            return dict(cfg.params) if cfg else {}
        return dict(row.value)

    def _rules(self, schema_cls, domain_key: str) -> dict:
        return {"json_schema": schema_cls.model_json_schema(), "hard_limits": {
            k: str(v) for k, v in HARD_LIMITS.items()}, "hard_limits_domain": domain_key}

    def _hard_key(self, d: Domain, name: str) -> str:
        if d.key == "system":
            return f"system:{name}"
        if d.key == "trading_mode":
            return f"trading_mode:{name}"
        return d.key

    def _audit(self, s, principal: Principal, action: str, domain: str, name: str | None, outcome: str,
               from_v=None, to_v=None, note=None, detail=None) -> None:
        s.add(ConfigurationAuditLog(ts=_now(), actor=principal.name, role=principal.role, client_ip=principal.ip,
                                    action=action, domain=domain, name=name, from_version=from_v, to_version=to_v,
                                    outcome=outcome, note=(note or "")[:512] or None, detail=detail))

    def _audit_rejection(self, principal, action, domain, name, err: ConfigError, note=None, from_v=None):
        with self.sf() as s:
            self._audit(s, principal, action, domain, name, "REJECTED" if err.code != "CONFIRMATION_REQUIRED"
                        else "NEEDS_CONFIRMATION", from_v=from_v, note=note,
                        detail={"code": err.code, "message": err.message, "details": err.details})
            s.commit()

    def _require(self, principal: Principal, role: str) -> None:
        order = {"viewer": 0, "operator": 1, "admin": 2}
        if order.get(principal.role, 0) < order[role]:
            raise ConfigError(403, "FORBIDDEN", f"role '{principal.role}' cannot perform this action (needs {role})")

    def _session_info(self) -> dict:
        try:
            st = self.engine_state() or {}
        except Exception:
            st = {}
        return {"active": st.get("state") in ("RUNNING", "PAUSED", "HALTED", "STARTING"), "state": st.get("state")}

    def _validation_program(self, s) -> int | None:
        p = s.scalar(select(ValidationProgram).where(ValidationProgram.status == "ACTIVE"))
        return p.id if p else None

    def _notify(self, domain: str, name: str) -> None:
        for fn in self.listeners:
            try:
                fn(domain, name)
            except Exception:
                log.exception("config listener failed for %s/%s", domain, name)

    # ------------------------------------------------------------------ serialisation
    def _entity(self, s, d: Domain, row) -> dict:
        name = row.code if d.key == "strategy" else row.name
        out = {"domain": d.key, "id": row.id, "name": name, "value": self._value(s, d, row), "version": row.version,
               "enabled": row.enabled, "created_at": _iso(row.created_at), "updated_at": _iso(getattr(row, "updated_at", None)),
               "description": getattr(row, "description", None)}
        for attr in ("provider_type", "kind", "is_default", "is_active", "strategy_type", "experimental"):
            if hasattr(row, attr):
                out[attr] = getattr(row, attr)
        if d.key == "strategy":
            out["label"] = row.name
            out["required_agents"] = sorted(strategy_class(row.strategy_type).required_agents)
        if d.key == "ai_model":
            prov = s.get(AIProvider, row.provider_id)
            out["provider"] = prov.name if prov else None
            out["provider_type"] = prov.provider_type if prov else None
        if d.key == "agent":
            out["label"] = AGENT_LABELS[row.name]
            out["mandatory"] = row.name in MANDATORY_AGENTS
            out["model_applicable"] = LLM_CAPABLE_AGENTS.get(row.name)
            out["confidence_applicable"] = row.name in CONFIDENCE_AGENTS
            out["required_by"] = self._required_by(s, row.name)
        if d.key in ("market_data_provider", "news_provider", "ai_provider"):
            meta = d.types.get(row.provider_type, {})
            out["type_label"] = meta.get("label")
            out["is_real_data"] = meta.get("is_real")
        if d.key == "universe":
            out["eligibility"] = row.eligibility
            out["validated_at"] = _iso(row.validated_at)
        if hasattr(row, "last_test_at"):
            out["status"] = {"last_test_at": _iso(row.last_test_at),
                             "last_test_ok": row.last_test_ok, "last_latency_ms": row.last_latency_ms,
                             "last_success_at": _iso(row.last_success_at),
                             "last_error": row.last_error}
        if d.has_credentials:
            out["credential_fields_expected"] = d.credential_fields(row)
            out.update(secrets.describe(getattr(row, "credentials_encrypted", None)))
        out["session_protected"] = d.session_protected or (d.key == "system" and name in SESSION_PROTECTED_SYSTEM)
        return out

    # ------------------------------------------------------------------ read API
    def catalogue(self) -> list[dict]:
        return [{"domain": d.key, "label": d.label, "creatable": d.creatable, "deletable": d.deletable,
                 "has_credentials": d.has_credentials, "session_protected": d.session_protected,
                 "types": {k: {kk: vv for kk, vv in v.items() if kk != "schema"} for k, v in d.types.items()}}
                for d in DOMAINS.values()]

    def list(self, domain: str) -> list[dict]:
        d = self.domain(domain)
        with self.sf() as s:
            rows = s.scalars(select(d.model).order_by(d.model.id)).all()
            return [self._entity(s, d, r) for r in rows]

    def get(self, domain: str, name: str) -> dict:
        d = self.domain(domain)
        with self.sf() as s:
            return self._entity(s, d, self._row(s, d, name))

    def get_value(self, domain: str, name: str) -> dict:
        return self.get(domain, name)["value"]

    def schema(self, domain: str, name: str | None = None, type_: str | None = None) -> dict:
        d = self.domain(domain)
        if name:
            with self.sf() as s:
                row = self._row(s, d, name)
                cls = self.schema_class(d, row)
        else:
            cls = self.schema_class(d, None, name=name, type_=type_)
        return cls.model_json_schema()

    def versions(self, domain: str, name: str) -> list[dict]:
        self.domain(domain)
        with self.sf() as s:
            rows = s.scalars(select(ConfigurationVersion).where(ConfigurationVersion.domain == domain,
                                                                ConfigurationVersion.name == name)
                             .order_by(ConfigurationVersion.version.desc())).all()
            return [{"version": r.version, "value": r.value, "enabled": r.enabled, "note": r.change_note,
                     "impact": r.impact, "by": r.created_by, "created_at": _iso(r.created_at)} for r in rows]

    def audit_log(self, domain: str | None = None, name: str | None = None, action: str | None = None,
                  outcome: str | None = None, limit: int = 200) -> list[dict]:
        with self.sf() as s:
            q = select(ConfigurationAuditLog).order_by(ConfigurationAuditLog.id.desc()).limit(min(limit, 2000))
            if domain:
                q = q.where(ConfigurationAuditLog.domain == domain)
            if name:
                q = q.where(ConfigurationAuditLog.name == name)
            if action:
                q = q.where(ConfigurationAuditLog.action == action)
            if outcome:
                q = q.where(ConfigurationAuditLog.outcome == outcome)
            return [{"id": a.id, "ts": a.ts.replace(tzinfo=UTC).isoformat(), "actor": a.actor, "role": a.role,
                     "ip": a.client_ip, "action": a.action, "domain": a.domain, "name": a.name,
                     "from_version": a.from_version, "to_version": a.to_version, "outcome": a.outcome, "note": a.note,
                     "detail": a.detail} for a in s.scalars(q)]

    def current_sources(self) -> dict[str, int]:
        """Current version of every configuration that feeds the runtime snapshot."""
        out = {}
        with self.sf() as s:
            for key in ("system", "trading_mode", "risk", "agent", "universe", "strategy", "market_data_provider"):
                d = DOMAINS[key]
                for r in s.scalars(select(d.model)).all():
                    nm = r.code if key == "strategy" else r.name
                    out[f"{key}/{nm}"] = r.version
        return out

    # ------------------------------------------------------------------ validation pipeline
    def _validate(self, s, d: Domain, row, name: str, value: dict, type_: str | None = None) -> dict:
        cls = self.schema_class(d, row, name=name, type_=type_)
        try:
            clean = cls.model_validate(value).model_dump(mode="json")
        except ValidationError as e:
            raise ConfigError(422, "VALIDATION_FAILED", "configuration failed validation", _err_list(e)) from e
        hk = self._hard_key(d, name)
        viol = hard_limit_violations(hk, clean)
        if d.key == "agent":
            viol += hard_limit_violations("agent", clean)
        if d.key == "strategy" and clean.get("min_reward_risk", 99) < HARD_LIMITS["min_reward_risk_min"]:
            viol.append("strategy min_reward_risk below hard limit")
        if viol:
            raise ConfigError(422, "HARD_LIMIT_VIOLATION", "a mandatory safety limit would be exceeded", viol)
        self._dependencies(s, d, row, name, clean)
        return clean

    def _required_by(self, s, agent: str) -> list[str]:
        out = []
        for st in s.scalars(select(Strategy).where(Strategy.enabled.is_(True))).all():
            if agent in strategy_class(st.strategy_type).required_agents:
                out.append(st.code)
        return out

    def _model_exists(self, s, model_name: str | None, kind: str = "chat") -> str | None:
        if not model_name:
            return None
        m = s.scalar(select(AIModel).where(AIModel.name == model_name))
        if m is None:
            return f"AI model '{model_name}' does not exist"
        if m.kind != kind:
            return f"AI model '{model_name}' is a {m.kind} model, expected {kind}"
        return None

    def _dependencies(self, s, d: Domain, row, name: str, v: dict) -> None:
        problems: list[str] = []
        if d.key == "agent":
            if name in MANDATORY_AGENTS and not v["enabled"]:
                problems.append(f"the {name} agent is mandatory and cannot be disabled")
            req = self._required_by(s, name)
            if not v["enabled"] and req:
                problems.append(f"the {name} agent is required by enabled strategy {', '.join(req)}")
            if name == "technical" and not v["enabled"]:
                problems.append("the technical agent produces every signal and cannot be disabled")
            if (v.get("model") or v.get("fallback_model")) and name not in LLM_CAPABLE_AGENTS:
                problems.append(f"the {name} agent is deterministic and does not use an AI model")
            for k in ("model", "fallback_model"):
                p = self._model_exists(s, v.get(k))
                if p:
                    problems.append(p)
            if v.get("model") and v.get("model") == v.get("fallback_model"):
                problems.append("fallback model must differ from the primary model")
            if v.get("confidence_threshold") is not None and name not in CONFIDENCE_AGENTS:
                problems.append(f"the {name} agent has no confidence score; threshold not applicable")
        elif d.key == "ai_model":
            fb = v.get("fallback_model")
            if fb:
                if fb == name:
                    problems.append("a model cannot be its own fallback")
                seen, cur = {name}, fb
                while cur:
                    if cur in seen:
                        problems.append("fallback chain contains a cycle")
                        break
                    seen.add(cur)
                    m = s.scalar(select(AIModel).where(AIModel.name == cur))
                    if m is None:
                        problems.append(f"fallback model '{cur}' does not exist")
                        break
                    cur = (m.value or {}).get("fallback_model")
                    if len(seen) > 4:
                        problems.append("fallback chain longer than 3")
                        break
        elif d.key == "strategy":
            missing = [a for a in strategy_class(row.strategy_type).required_agents
                       if not self._agent_enabled(s, a)] if row is not None and row.enabled else []
            if missing:
                problems.append(f"strategy requires agents that are disabled: {', '.join(missing)}")
        elif d.key == "universe":
            if len(v["symbols"]) == 0 and row is not None and row.is_active:
                problems.append("the active universe cannot be empty")
            if row is not None and row.is_active and len(v["symbols"]) > MAX_ACTIVE_SYMBOLS:
                problems.append(f"the active universe is limited to {MAX_ACTIVE_SYMBOLS} symbols")
        elif d.key == "trading_mode" and name == "live" and v.get("enabled"):
            problems.append("live trading is not available in this release")
        elif d.key == "system" and name == "market_calendar":
            pass
        if problems:
            raise ConfigError(422, "DEPENDENCY_CHECK_FAILED", "configuration conflicts with other settings", problems)

    def _agent_enabled(self, s, agent: str) -> bool:
        r = s.scalar(select(AgentConfig).where(AgentConfig.name == agent))
        return bool(r and r.enabled and (r.value or {}).get("enabled", True))

    # ------------------------------------------------------------------ impact assessment
    def _impact(self, d: Domain, name: str, old: dict | None, new: dict, row=None) -> list[str]:
        out: list[str] = []
        if old is None:
            return out
        if d.key == "risk":
            for k in RISK_INCREASE_IF_HIGHER:
                if k in new and k in old and new[k] > old[k]:
                    out.append(f"risk increase: {k} {old[k]} -> {new[k]}")
            for k in RISK_INCREASE_IF_LOWER:
                if k in new and k in old and new[k] < old[k]:
                    out.append(f"risk increase: {k} {old[k]} -> {new[k]}")
            for k in RISK_INCREASE_IF_ENABLED:
                if new.get(k) and not old.get(k):
                    out.append(f"risk increase: {k} enabled")
            if old.get("trailing_enabled") and not new.get("trailing_enabled"):
                out.append("trailing stop disabled")
        elif d.key == "trading_mode" and name == "paper":
            if new["virtual_capital"] != old["virtual_capital"]:
                out.append(f"virtual capital {old['virtual_capital']} -> {new['virtual_capital']} (changes position sizes)")
            for k in ("slippage_bps", "assumed_spread_bps", "latency_ms"):
                if new[k] < old[k]:
                    out.append(f"less conservative execution: {k} {old[k]} -> {new[k]}")
            if old.get("enabled") and not new.get("enabled"):
                out.append("paper trading disabled")
        elif d.key == "agent":
            if old.get("enabled") and not new.get("enabled"):
                out.append(f"{name} agent disabled")
            op, np_ = old.get("params", {}), new.get("params", {})
            order = ["reject", "allow_reduced_size", "allow"]
            if "unavailable_policy" in np_ and order.index(np_["unavailable_policy"]) > order.index(op.get("unavailable_policy", "reject")):
                out.append(f"news fail-safe loosened: {op.get('unavailable_policy')} -> {np_['unavailable_policy']}")
            if old.get("confidence_threshold") is not None and (new.get("confidence_threshold") is None or
                                                               new["confidence_threshold"] < old["confidence_threshold"]):
                out.append("confidence threshold lowered or removed")
            for k in ("max_atr_pct", "max_relative_volume", "max_bar_move_atr", "abnormal_index_move_pct",
                      "high_impact_threshold", "max_wait_bars"):
                if k in np_ and k in op and np_[k] > op[k]:
                    out.append(f"filter loosened: {k} {op[k]} -> {np_[k]}")
            if op.get("require_market_alignment") and not np_.get("require_market_alignment", True):
                out.append("market alignment check disabled")
        elif d.key == "strategy":
            out.append("strategy parameters change signal generation")
        elif d.key == "system" and name == "session":
            if new["no_entry_before"] < old["no_entry_before"] or new["no_entry_after"] > old["no_entry_after"]:
                out.append("entry window widened")
            if new["square_off_at"] > old["square_off_at"]:
                out.append("square-off moved later")
        elif d.key == "system" and name == "data_freshness":
            for k in ("max_bar_age_seconds", "max_quote_age_seconds", "tick_max_age_seconds"):
                if new[k] > old[k]:
                    out.append(f"staler data accepted: {k} {old[k]} -> {new[k]}")
        elif d.key == "system" and name == "market_calendar":
            removed = {h["date"] for h in old.get("holidays", [])} - {h["date"] for h in new.get("holidays", [])}
            if removed:
                out.append(f"holidays removed: {sorted(removed)}")
        elif d.key == "universe":
            of, nf = old.get("filters", {}), new.get("filters", {})
            for k in ("max_spread_pct", "max_price", "max_atr_pct"):
                if nf.get(k, 0) > of.get(k, 0):
                    out.append(f"filter loosened: {k}")
            for k in ("min_avg_daily_traded_value", "min_avg_daily_volume", "min_price", "min_atr_pct"):
                if nf.get(k, 0) < of.get(k, 0):
                    out.append(f"filter loosened: {k}")
            added = set(new.get("symbols", [])) - set(old.get("symbols", []))
            if added and row is not None and row.is_active:
                out.append(f"{len(added)} symbol(s) added to the active universe")
        elif d.key in ("market_data_provider", "news_provider"):
            if old.get("role") == "primary" and new.get("role") != "primary":
                out.append("primary provider demoted")
        return out

    # ------------------------------------------------------------------ write API
    def _bump(self, s, d: Domain, row, name: str, value: dict, principal: Principal, note: str | None,
              impact: list[str], action: str) -> int:
        from_v = row.version
        new_v = from_v + 1
        if d.key == "strategy":
            s.add(StrategyConfig(strategy_id=row.id, version=new_v, params=value, is_active=True,
                                 change_note=note, created_by=principal.name))
            s.execute(update(StrategyConfig).where(StrategyConfig.strategy_id == row.id,
                                                   StrategyConfig.version != new_v).values(is_active=False))
        else:
            row.value = value
        row.version = new_v
        row.validation_rules = self._rules(self.schema_class(d, row), self._hard_key(d, name))
        s.add(ConfigurationVersion(domain=d.key, name=name, version=new_v, value=value, enabled=row.enabled,
                                   change_note=note, impact=impact or None, created_by=principal.name))
        sess = self._session_info()
        protected = d.session_protected or (d.key == "system" and name in SESSION_PROTECTED_SYSTEM)
        prog = self._validation_program(s)
        detail = {"impact": impact, "pending_for_running_session": bool(sess["active"] and protected),
                  "engine_state": sess["state"], "validation_program": prog}
        self._audit(s, principal, action, d.key, name, "APPLIED", from_v, new_v, note, detail)
        if prog and protected:
            s.add(RiskEvent(ts=_now(), event_type="CONFIG_CHANGED_DURING_VALIDATION", severity="WARN",
                            detail={"domain": d.key, "name": name, "version": new_v, "actor": principal.name}))
        return new_v

    def _result(self, s, d, row, impact, new_v) -> dict:
        sess = self._session_info()
        protected = d.session_protected or (d.key == "system" and row.name in SESSION_PROTECTED_SYSTEM
                                            if d.key != "strategy" else d.session_protected)
        ent = self._entity(s, d, row)
        ent["impact"] = impact
        ent["applies"] = ("next session or explicit safe transition (engine is running on a frozen snapshot)"
                          if sess["active"] and protected else "immediately")
        return ent

    def update(self, domain: str, name: str, value: dict, principal: Principal, note: str | None = None,
               confirm: bool = False, expected_version: int | None = None, action: str = "UPDATE") -> dict:
        d = self.domain(domain)
        self._require(principal, "admin")
        try:
            with self.sf() as s:
                row = self._row(s, d, name)
                if expected_version is not None and expected_version != row.version:
                    raise ConfigError(409, "VERSION_CONFLICT",
                                      f"{domain}/{name} is at version {row.version}, not {expected_version}; reload and retry")
                old = self._value(s, d, row)
                clean = self._validate(s, d, row, name, value)
                if clean == old:
                    return {**self._entity(s, d, row), "impact": [], "applies": "no change"}
                impact = self._impact(d, name, old, clean, row)
                if impact and not confirm:
                    raise ConfigError(409, "CONFIRMATION_REQUIRED", "this change needs explicit confirmation", impact)
                new_v = self._bump(s, d, row, name, clean, principal, note, impact, action)
                s.commit()
                res = self._result(s, d, row, impact, new_v)
        except ConfigError as e:
            self._audit_rejection(principal, action, domain, name, e, note)
            raise
        self._notify(domain, name)
        return res

    def set_enabled(self, domain: str, name: str, enabled: bool, principal: Principal, note: str | None = None,
                    confirm: bool = False) -> dict:
        d = self.domain(domain)
        self._require(principal, "admin")
        action = "ENABLE" if enabled else "DISABLE"
        try:
            with self.sf() as s:
                row = self._row(s, d, name)
                if row.enabled == enabled:
                    return self._entity(s, d, row)
                if d.key == "strategy":
                    raise ConfigError(422, "USE_ACTIVATE", "use activate/deactivate for strategies")
                if d.key == "agent":
                    val = {**self._value(s, d, row), "enabled": enabled}
                    self._dependencies(s, d, row, name, val)
                if d.key == "trading_mode" and name == "live" and enabled:
                    raise ConfigError(422, "LIVE_UNAVAILABLE", "live trading is not available in this release")
                if d.key == "ai_model" and not enabled:
                    users = [a.name for a in s.scalars(select(AgentConfig)).all()
                             if name in ((a.value or {}).get("model"), (a.value or {}).get("fallback_model"))]
                    if users and not confirm:
                        raise ConfigError(409, "CONFIRMATION_REQUIRED", "model is used by agents",
                                          [f"used by agent {u}; it will fall back" for u in users])
                if d.key == "universe" and not enabled and row.is_active:
                    raise ConfigError(422, "ACTIVE_UNIVERSE", "activate another universe first")
                if d.key in ("market_data_provider", "news_provider") and not enabled and (row.value or {}).get("role") == "primary" and not confirm:
                    raise ConfigError(409, "CONFIRMATION_REQUIRED", "disabling the primary provider", ["primary provider disabled"])
                if not enabled and d.key == "agent" and not confirm:
                    raise ConfigError(409, "CONFIRMATION_REQUIRED", "disabling an agent", [f"{name} agent disabled"])
                if d.key == "agent":
                    row.value = {**row.value, "enabled": enabled}
                row.enabled = enabled
                new_v = self._bump(s, d, row, name, self._value(s, d, row), principal, note,
                                   [f"{action.lower()}d"], action)
                s.commit()
                res = self._result(s, d, row, [], new_v)
        except ConfigError as e:
            self._audit_rejection(principal, action, domain, name, e, note)
            raise
        self._notify(domain, name)
        return res

    def rollback(self, domain: str, name: str, to_version: int, principal: Principal, note: str | None = None,
                 confirm: bool = False) -> dict:
        with self.sf() as s:
            v = s.scalar(select(ConfigurationVersion).where(ConfigurationVersion.domain == domain,
                                                            ConfigurationVersion.name == name,
                                                            ConfigurationVersion.version == to_version))
        if v is None:
            err = ConfigError(404, "VERSION_NOT_FOUND", f"{domain}/{name} has no version {to_version}")
            self._audit_rejection(principal, "ROLLBACK", domain, name, err, note)
            raise err
        # the old value is re-validated against TODAY's rules and hard limits
        return self.update(domain, name, v.value, principal, note or f"rollback to v{to_version}", confirm,
                           action="ROLLBACK")

    def create(self, domain: str, name: str, value: dict, principal: Principal, note: str | None = None, *,
               provider_type: str | None = None, kind: str | None = None, provider: str | None = None,
               description: str | None = None, credentials: dict | None = None, enabled: bool = True,
               strategy_type: str | None = None, universe_kind: str = "custom") -> dict:
        d = self.domain(domain)
        self._require(principal, "admin")
        try:
            if not d.creatable:
                raise ConfigError(405, "NOT_CREATABLE", f"{domain} entries cannot be created")
            import re

            if not re.fullmatch(r"[A-Za-z0-9_.\-]{2,64}", name or ""):
                raise ConfigError(422, "INVALID_NAME", "name must be 2-64 chars of letters, digits, _ . -")
            with self.sf() as s:
                col = d.model.code if d.key == "strategy" else d.model.name
                if s.scalar(select(d.model).where(col == name)) is not None:
                    raise ConfigError(409, "ALREADY_EXISTS", f"{domain} '{name}' already exists")
                kw: dict = {}
                if d.key in ("market_data_provider", "news_provider", "ai_provider"):
                    if provider_type not in d.types:
                        raise ConfigError(422, "UNKNOWN_TYPE", f"provider_type must be one of {sorted(d.types)}")
                    kw["provider_type"] = provider_type
                if d.key == "ai_model":
                    p = s.scalar(select(AIProvider).where(AIProvider.name == provider))
                    if p is None:
                        raise ConfigError(422, "UNKNOWN_PROVIDER", f"AI provider '{provider}' does not exist")
                    kw.update(provider_id=p.id, kind=kind or ("sentiment" if p.provider_type == "huggingface_local" else "chat"))
                if d.key == "universe":
                    kw["kind"] = universe_kind
                if d.key == "strategy":
                    if strategy_type not in STRATEGY_TYPES:
                        raise ConfigError(422, "UNKNOWN_TYPE", f"strategy_type must be one of {sorted(STRATEGY_TYPES)}")
                    kw.update(strategy_type=strategy_type, experimental=True, enabled=False,
                              name=description or name)
                cls = self.schema_class(d, None, name=name, type_=provider_type or strategy_type)
                try:
                    clean = cls.model_validate(value or {}).model_dump(mode="json")
                except ValidationError as e:
                    raise ConfigError(422, "VALIDATION_FAILED", "configuration failed validation", _err_list(e)) from e
                viol = hard_limit_violations(self._hard_key(d, name), clean)
                if viol:
                    raise ConfigError(422, "HARD_LIMIT_VIOLATION", "a mandatory safety limit would be exceeded", viol)
                self._dependencies(s, d, None, name, clean)
                rules = self._rules(cls, self._hard_key(d, name))
                if d.key == "strategy":
                    row = d.model(code=name, version=1, validation_rules=rules, description=description, **kw)
                    s.add(row)
                    s.flush()
                    s.add(StrategyConfig(strategy_id=row.id, version=1, params=clean, is_active=True,
                                         change_note=note, created_by=principal.name))
                else:
                    row = d.model(name=name, value=clean, validation_rules=rules, version=1, enabled=enabled,
                                  description=description, **kw)
                    if credentials and d.has_credentials:
                        row.credentials_encrypted = secrets.encrypt({k: v for k, v in credentials.items() if v})
                    s.add(row)
                    s.flush()
                s.add(ConfigurationVersion(domain=d.key, name=name, version=1, value=clean, enabled=row.enabled,
                                           change_note=note, created_by=principal.name))
                self._audit(s, principal, "CREATE", d.key, name, "APPLIED", None, 1, note,
                            {"provider_type": provider_type, "credentials_set": bool(credentials)})
                s.commit()
                res = self._entity(s, d, row)
        except ConfigError as e:
            self._audit_rejection(principal, "CREATE", domain, name, e, note)
            raise
        self._notify(domain, name)
        return res

    def delete(self, domain: str, name: str, principal: Principal, confirm: bool = False) -> dict:
        d = self.domain(domain)
        self._require(principal, "admin")
        try:
            if not d.deletable:
                raise ConfigError(405, "NOT_DELETABLE", f"{domain} entries cannot be deleted")
            if not confirm:
                raise ConfigError(409, "CONFIRMATION_REQUIRED", "deleting a configuration", [f"delete {domain}/{name}"])
            with self.sf() as s:
                row = self._row(s, d, name)
                if d.key == "ai_provider" and s.scalar(select(func.count(AIModel.id)).where(AIModel.provider_id == row.id)):
                    raise ConfigError(422, "IN_USE", "delete the provider's models first")
                if d.key == "ai_model":
                    users = [a.name for a in s.scalars(select(AgentConfig)).all()
                             if name in ((a.value or {}).get("model"), (a.value or {}).get("fallback_model"))]
                    fb = [m.name for m in s.scalars(select(AIModel)).all() if (m.value or {}).get("fallback_model") == name]
                    if users or fb:
                        raise ConfigError(422, "IN_USE", "model is referenced", {"agents": users, "models": fb})
                if d.key == "universe" and row.is_active:
                    raise ConfigError(422, "ACTIVE_UNIVERSE", "cannot delete the active universe")
                if d.key in ("market_data_provider", "news_provider") and (row.value or {}).get("role") == "primary":
                    raise ConfigError(422, "PRIMARY_PROVIDER", "choose another primary provider first")
                snapshot = self._value(s, d, row)
                s.delete(row)
                self._audit(s, principal, "DELETE", d.key, name, "APPLIED", row.version, None, None, {"last_value": snapshot})
                s.commit()
        except ConfigError as e:
            self._audit_rejection(principal, "DELETE", domain, name, e)
            raise
        self._notify(domain, name)
        return {"deleted": f"{domain}/{name}"}

    def set_credentials(self, domain: str, name: str, credentials: dict, principal: Principal) -> dict:
        d = self.domain(domain)
        self._require(principal, "admin")
        try:
            if not d.has_credentials:
                raise ConfigError(422, "NO_CREDENTIALS", f"{domain} has no credentials")
            with self.sf() as s:
                row = self._row(s, d, name)
                allowed = set(d.credential_fields(row))
                bad = set(credentials) - allowed
                if bad:
                    raise ConfigError(422, "UNKNOWN_CREDENTIAL_FIELD", f"allowed fields: {sorted(allowed)}", sorted(bad))
                current = secrets.decrypt(row.credentials_encrypted)
                for k, v in credentials.items():
                    if v in (None, ""):
                        current.pop(k, None)
                    else:
                        current[k] = str(v)
                row.credentials_encrypted = secrets.encrypt(current) if current else None
                if hasattr(row, "last_test_ok"):
                    row.last_test_ok = None
                self._audit(s, principal, "CREDENTIALS_UPDATED", d.key, name, "APPLIED", row.version, row.version,
                            None, {"fields": sorted(credentials)})   # values are never logged
                s.commit()
                res = self._entity(s, d, row)
        except ConfigError as e:
            self._audit_rejection(principal, "CREDENTIALS_UPDATED", domain, name, e)
            raise
        self._notify(domain, name)
        return res

    def credentials(self, domain: str, name: str) -> dict:
        """Backend-internal: decrypted credentials. Never expose through the API."""
        d = self.domain(domain)
        with self.sf() as s:
            return secrets.decrypt(getattr(self._row(s, d, name), "credentials_encrypted", None))

    # ------------------------------------------------------------------ special operations
    def set_default_model(self, name: str, principal: Principal) -> dict:
        self._require(principal, "admin")
        with self.sf() as s:
            m = self._row(s, DOMAINS["ai_model"], name)
            if not m.enabled:
                err = ConfigError(422, "MODEL_DISABLED", "enable the model before making it the default")
                self._audit_rejection(principal, "SET_DEFAULT_MODEL", "ai_model", name, err)
                raise err
            prev = s.scalar(select(AIModel).where(AIModel.kind == m.kind, AIModel.is_default.is_(True)))
            s.execute(update(AIModel).where(AIModel.kind == m.kind).values(is_default=False))
            m.is_default = True
            self._audit(s, principal, "SET_DEFAULT_MODEL", "ai_model", name, "APPLIED", m.version, m.version, None,
                        {"kind": m.kind, "previous_default": prev.name if prev else None})
            s.commit()
            res = self._entity(s, DOMAINS["ai_model"], m)
        self._notify("ai_model", name)
        return res

    def activate_strategy(self, code: str, principal: Principal, confirm: bool = False, note: str | None = None) -> dict:
        """Only one strategy is enabled at a time (each must be tested independently)."""
        self._require(principal, "admin")
        try:
            with self.sf() as s:
                st = self._row(s, DOMAINS["strategy"], code)
                cls = strategy_class(st.strategy_type)
                missing = [a for a in cls.required_agents if not self._agent_enabled(s, a)]
                if missing:
                    raise ConfigError(422, "DEPENDENCY_CHECK_FAILED", "strategy requires disabled agents", missing)
                current = s.scalars(select(Strategy).where(Strategy.enabled.is_(True))).all()
                if st.enabled and len(current) == 1:
                    return self._entity(s, DOMAINS["strategy"], st)
                impact = [f"active strategy {', '.join(c.code for c in current) or 'none'} -> {code}"]
                if cls.experimental or st.experimental:
                    impact.append(f"{code} is experimental: backtest it independently before paper trading")
                if not confirm:
                    raise ConfigError(409, "CONFIRMATION_REQUIRED", "changing the active strategy", impact)
                for c in current:
                    c.enabled = False
                st.enabled = True
                self._audit(s, principal, "ACTIVATE_STRATEGY", "strategy", code, "APPLIED", st.version, st.version, note,
                            {"impact": impact, "previous": [c.code for c in current],
                             "pending_for_running_session": self._session_info()["active"]})
                s.commit()
                res = self._entity(s, DOMAINS["strategy"], st)
        except ConfigError as e:
            self._audit_rejection(principal, "ACTIVATE_STRATEGY", "strategy", code, e, note)
            raise
        self._notify("strategy", code)
        return res

    def activate_universe(self, name: str, principal: Principal, confirm: bool = False) -> dict:
        self._require(principal, "admin")
        try:
            with self.sf() as s:
                u = self._row(s, DOMAINS["universe"], name)
                if not u.enabled:
                    raise ConfigError(422, "DISABLED", "enable the universe first")
                syms = (u.value or {}).get("symbols", [])
                if not syms:
                    raise ConfigError(422, "EMPTY", "universe has no symbols")
                if len(syms) > MAX_ACTIVE_SYMBOLS:
                    raise ConfigError(422, "TOO_LARGE", f"limit is {MAX_ACTIVE_SYMBOLS} symbols")
                cur = s.scalar(select(TradingUniverse).where(TradingUniverse.is_active.is_(True)))
                if cur is not None and cur.id == u.id:
                    return self._entity(s, DOMAINS["universe"], u)
                impact = [f"active universe {cur.name if cur else 'none'} -> {name} ({len(syms)} symbols)"]
                if not confirm:
                    raise ConfigError(409, "CONFIRMATION_REQUIRED", "changing the trading universe", impact)
                s.execute(update(TradingUniverse).values(is_active=False))
                u.is_active = True
                self._audit(s, principal, "ACTIVATE_UNIVERSE", "universe", name, "APPLIED", u.version, u.version, None,
                            {"impact": impact, "pending_for_running_session": self._session_info()["active"]})
                s.commit()
                res = self._entity(s, DOMAINS["universe"], u)
        except ConfigError as e:
            self._audit_rejection(principal, "ACTIVATE_UNIVERSE", "universe", name, e)
            raise
        self._notify("universe", name)
        return res

    def set_role(self, domain: str, name: str, role: str, principal: Principal, confirm: bool = False) -> dict:
        """Make a provider primary/fallback; demotes any previous holder of that role."""
        d = self.domain(domain)
        if d.key not in ("market_data_provider", "news_provider"):
            raise ConfigError(422, "NOT_A_PROVIDER", "roles apply to providers only")
        with self.sf() as s:
            row = self._row(s, d, name)
            if role in ("primary", "fallback") and not row.enabled:
                err = ConfigError(422, "DISABLED", "enable the provider first")
                self._audit_rejection(principal, "SET_ROLE", domain, name, err)
                raise err
            others = [r for r in s.scalars(select(d.model)).all() if r.id != row.id and (r.value or {}).get("role") == role]
            if d.key == "market_data_provider" and role == "fallback":
                prim = next((r for r in s.scalars(select(d.model)).all() if (r.value or {}).get("role") == "primary"), None)
                if prim and MARKET_DATA_TYPES[prim.provider_type]["is_real"] and not MARKET_DATA_TYPES[row.provider_type]["is_real"]:
                    err = ConfigError(422, "MOCK_FALLBACK", "a mock/synthetic provider cannot be the fallback for real data")
                    self._audit_rejection(principal, "SET_ROLE", domain, name, err)
                    raise err
        demote = "standby" if d.key == "market_data_provider" else "supplementary"
        for o in others:
            self.update(domain, o.name, {**o.value, "role": demote}, principal, f"demoted: {name} is now {role}", True)
        return self.update(domain, name, {**row.value, "role": role}, principal, f"role -> {role}", confirm or True)

    def record_status(self, domain: str, name: str, ok: bool, latency_ms: float | None, error: str | None,
                      success: bool | None = None) -> None:
        d = self.domain(domain)
        with self.sf() as s:
            row = self._row(s, d, name)
            row.last_test_at, row.last_test_ok, row.last_latency_ms = _now(), ok, latency_ms
            row.last_error = (error or "")[:1000] or None
            if ok or success:
                row.last_success_at = _now()
            s.commit()

    def audit_action(self, principal: Principal, action: str, domain: str, name: str | None, outcome: str,
                     note: str | None = None, detail: dict | None = None) -> None:
        with self.sf() as s:
            self._audit(s, principal, action, domain, name, outcome, note=note, detail=detail)
            s.commit()

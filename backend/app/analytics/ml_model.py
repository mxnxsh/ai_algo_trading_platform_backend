"""RESEARCH-ONLY trade-quality model (XGBoost). It is never consulted by the decision engine.

Trains on backtest trades (features at entry → win/loss after costs) with a strictly chronological
60/20/20 split and reports out-of-sample AUC against a constant baseline. Small samples are refused.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

NUMERIC = ["rsi", "atr_pct", "rel_volume", "momentum_score", "liquidity_score", "spread_pct", "market_strength",
           "nifty_change_pct"]
MIN_TRADES = 100


def _frame(trades: list[dict]) -> pd.DataFrame:
    rows = []
    for t in trades:
        f = t.get("features") or {}
        row = {k: f.get(k) for k in NUMERIC}
        close, vwap, e9, e21 = f.get("close"), f.get("vwap"), f.get("ema_fast"), f.get("ema_slow")
        row["vwap_dist_pct"] = (close / vwap - 1) * 100 if close and vwap else None
        row["ema_spread_pct"] = (e9 / e21 - 1) * 100 if e9 and e21 else None
        row["is_long"] = 1.0 if t["side"] == "LONG" else 0.0
        row["trend_up"] = 1.0 if f.get("trend_5m") == "UP" else 0.0
        row["y"] = 1 if t["net_pnl"] > 0 else 0
        row["entry_at"] = t["entry_at"]
        rows.append(row)
    return pd.DataFrame(rows).sort_values("entry_at")


def train_research_model(trades: list[dict], seed: int = 0) -> dict:
    if len(trades) < MIN_TRADES:
        return {"status": "insufficient_data", "trades": len(trades), "min_required": MIN_TRADES}
    from sklearn.metrics import accuracy_score, roc_auc_score
    from xgboost import XGBClassifier

    df = _frame(trades)
    X = df.drop(columns=["y", "entry_at"]).astype(float)
    y = df["y"].to_numpy()
    n = len(df)
    a, b = int(n * 0.6), int(n * 0.8)
    if len(set(y[:a])) < 2:
        return {"status": "single_class_in_training", "trades": n}
    model = XGBClassifier(n_estimators=200, max_depth=3, learning_rate=0.05, subsample=0.8, colsample_bytree=0.8,
                          random_state=seed, eval_metric="logloss")
    model.fit(X.iloc[:a], y[:a])
    out = {"status": "ok", "trades": n, "split": {"train": a, "validation": b - a, "test": n - b},
           "used_in_trading": False}
    for name, sl in (("validation", slice(a, b)), ("test", slice(b, n))):
        yt = y[sl]
        p = model.predict_proba(X.iloc[sl])[:, 1]
        auc = float(roc_auc_score(yt, p)) if len(set(yt)) > 1 else None
        out[name] = {"auc": None if auc is None else round(auc, 4),
                     "accuracy": round(float(accuracy_score(yt, (p > 0.5).astype(int))), 4),
                     "baseline_accuracy": round(float(max(yt.mean(), 1 - yt.mean())), 4)}
    imp = model.feature_importances_
    out["feature_importance"] = {c: round(float(v), 4) for c, v in sorted(zip(X.columns, imp), key=lambda x: -x[1])}
    out["interpretation"] = ("AUC near 0.5 means features carry no usable information about trade outcome. "
                             "Do not use this model for trading without a separate validated study.")
    return out


__all__ = ["train_research_model", "np"]

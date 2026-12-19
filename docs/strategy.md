# Strategy

## VWAP Pullback Scalping (`VWAP_PULLBACK`, enabled)

Evaluated on each **completed** 1-minute bar. Code: `backend/app/strategies/vwap_pullback.py`.

| # | Long condition | Short condition (mirror) |
|---|---|---|
| 1 | close > session VWAP | close < VWAP |
| 2 | EMA9 > EMA21 | EMA9 < EMA21 |
| 3 | latest *completed* 5m bar: EMA9 > EMA21 and close > EMA21 | inverse |
| 4 | within the last `pullback_lookback` bars the low came within `pullback_tolerance_atr`×ATR of EMA9 or EMA21, no close below EMA21 − tol, and close back above EMA9 | inverse |
| 5 | bullish confirmation candle (close in top 40% of range and green, bullish engulfing, or hammer) | bearish confirmation |
| 6 | relative volume (bar volume / mean of previous 20 bars) ≥ `min_rel_volume` | same |
| 7 | RSI14 in [`rsi_long_min`, `rsi_long_max`] (50–70) | RSI in [30, 50] |
| 8–10 | market, news, volatility/liquidity: decided by agents | same |

Shorts additionally require `allow_short` and the stock's `intraday_short_allowed` flag. Indian
cash-market shorts are intraday only (MIS) and are squared off the same day; whether a given stock
is MIS-shortable is broker-specific and must be confirmed with your broker.

### Stops, targets, exits

- Stop = the further of `stop_atr_mult`×ATR and the pullback swing low/high (−1 tick), capped at
  `max_stop_atr`×ATR, and **at least `min_stop_pct`% (default 0.25%) from entry**.
- Target = entry + `target_rr` × stop distance (default 3.0R gross).
- The risk engine then requires **net** reward/risk ≥ 2.0 after estimated charges at both stop and target.
- Trailing: after +`breakeven_at_r` R the stop moves to breakeven, then trails `trail_atr_mult`×ATR behind the best price. It only tightens.
- Time stop at `max_holding_minutes` (15). Opposite-signal exit. Abnormal adverse bar exit. EOD square-off at 15:15 IST.
- Entry window 09:30–14:45 IST.

### Why `min_stop_pct` exists (finding from the first synthetic runs)

With ₹1,00,000, no leverage and 0.25% risk (₹250), a 1-ATR stop on liquid large caps is often
0.1–0.2% of price. The share count is then capped by cash, not by risk, so the trade risks far less
than ₹250 while paying ~₹50 of round-trip charges. In that regime almost no trade can reach 2:1 net,
and those that do are dominated by costs. The floor makes position sizes use the risk budget.
This was a structural fix, not a tuning step on any evaluation data. It is recorded as part of
strategy version 1 defaults.

## Opening Range Breakout (`ORB`, experimental, disabled)

First 15-minute range; first breakout per side per day with relative volume ≥ 1.5 and price on the
right side of VWAP, entries before 11:00 IST. It cannot be enabled while another strategy is enabled
(enforced by the API), so each strategy is tested independently.

## Versioning

Parameters are never edited in place. Each change creates `strategy_configs.version + 1` with a
note and author, and a `STRATEGY_VERSION_CREATED` risk event (flagged WARN if a validation program
is active). Signal keys, trades and sessions carry the strategy version.

## Indicators

Own pandas/NumPy implementations (`backend/app/indicators/`), unit-tested:
EMA (SMA-seeded, α = 2/(n+1)), Wilder RSI and ATR, session VWAP (typical price, reset daily),
volume SMA20, relative volume (excludes current bar), candle patterns, pivot support/resistance
(confirmed pivots only). All are causal; a test asserts that truncating future data does not change
past values.

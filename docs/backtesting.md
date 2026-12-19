# Backtesting

## Data

Put one CSV per symbol in `data/historical/<SYMBOL>.csv`:

```
timestamp,open,high,low,close,volume[,bid,ask]
2026-11-02 09:15:00,1450.0,1451.2,1449.5,1450.8,12034
```

Naive timestamps are read as Asia/Kolkata. Add `NIFTY50.csv` for the market agent; otherwise it uses
the watchlist as a labelled proxy. Validate and import with:

```
python scripts/import_csv.py path/to/*.csv          # writes cleaned files to data/historical
python scripts/import_csv.py path/to/*.csv --load-db # also inserts into market_candles
```

The cleaner removes duplicates, invalid OHLC rows and out-of-session bars. It **counts missing bars
and never fills them**.

Sources of genuine 1-minute NSE data: Dhan `/charts/intraday` (with a Data API subscription; see
`DhanHistoricalProvider`) or a licensed vendor. The platform does not scrape exchange websites.

## Engine

`backend/app/backtesting/engine.py` runs the production components on a simulated clock:
strategy → LangGraph agents → risk engine → ExecutionGateway → PaperBroker fill model.

| Concern | Treatment |
|---|---|
| Look-ahead | Signal on bar t is decided at t+1m and fills from bar t+1. 5m trend uses only 5m bars with `available_at ≤ 1m bar close`. Test: corrupting future data leaves earlier trades identical. |
| News | Only articles with `published_at ≤ decision time`. With `news_mode=none` the news agent reports UNAVAILABLE and the chosen policy applies; the report says so. |
| Fills | Market orders cross an assumed spread + slippage; limits need a trade-through; stops fill at trigger or worse gap open; stop wins if a bar hits both; volume participation cap creates partial fills. |
| Costs | Brokerage, STT, NSE transaction charge, SEBI fee, IPFT, stamp duty, GST by trade date (`app/risk/charges.py`). Unverified schedule rows are flagged. Dates before 2023 raise an error until a schedule is added. |
| EOD | Monitoring exits from 15:15; anything still open at the last bar is force-closed and labelled `FORCED_EOD_CLOSE`. |
| Survivorship | Not handled automatically: include delisted/removed symbols in your dataset if you have them. |

## Validation protocol

- `split`: chronological 60% development / 20% validation / 20% out-of-sample by trading day, each
  segment warmed up with the previous day and traded only inside its own dates.
- `walk_forward`: rolling train/test windows. With a parameter grid, parameters are picked on train
  windows only; reported metrics are from test windows only.
- `comparative`: variants A (technical + risk), B (+ market), C (+ market + news), D (all agents) on
  identical data and candidates.

Run from the dashboard (Backtesting page) or:

```
python scripts/run_backtest.py --symbols RELIANCE,INFY,NIFTY50 --kind comparative
```

## Metrics

Win rate with Wilson 95% CI, profit factor, expectancy with bootstrap 95% CI, expectancy in R, max
drawdown (closed-trade equity), Sharpe/Sortino on daily returns, average win/loss, holding time,
breakdowns by regime, side, symbol and exit reason, agent decision and failed-check counts, and a
post-hoc counterfactual for rejected signals (gross R of a simple bracket) to estimate false negatives.

## Research ML model

`app/analytics/ml_model.py` trains an XGBoost classifier on backtest trade features with a
chronological 60/20/20 split and reports validation/test AUC against a baseline. It refuses fewer
than 100 trades and is never used by the decision engine.

## Results so far

No backtest on genuine market data has been run in this environment (no data or credentials were
available). Runs on synthetic random-walk data only verify engine mechanics; they say nothing about
whether the strategy has an edge. On synthetic data the strategy loses money after costs, which is the
expected result for a random walk.

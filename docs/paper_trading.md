# Paper Trading and the 60-Day Validation

## Engine modes

| Mode | Data | Clock | Eligible for validation |
|---|---|---|---|
| `dhan` | Dhan live feed (Full packets: LTP, volume, best bid/ask) + 6-day REST warm-up | real | **yes** |
| `mock` | MOCK random-walk ticks | real | no |
| `synthetic_replay` | two generated sessions, replayed bar by bar | simulated | no |
| `csv_replay` | your CSV files from `CSV_REPLAY_PATH` | simulated | no |

Controls (dashboard → Paper Trading, or API with `X-Admin-Token`):
`POST /api/engine/start {provider, confirm:true}`, `/stop {flatten, confirm}`, `/pause`, `/resume`,
`/kill-switch {active, flatten, confirm}`.

PAUSED stops new entries; stops, targets and monitoring keep working. Stop squares off by default.

## Order handling

See the PaperBroker docstring (`backend/app/execution/paper_broker.py`). In tick mode, market orders
fill at the live ask/bid after `latency_ms`, capped by the displayed size; stops trigger on LTP; limit
targets need a marketable quote or a trade through by one tick. Bracket stop/target orders are placed
automatically after an entry fill and re-anchored to the actual fill price.

## Restart recovery

Every order, fill, position, trade and portfolio snapshot is written to MySQL on each event. On
startup, sessions left RUNNING/PAUSED are marked INTERRUPTED. Resuming restores open orders,
positions, cash, blocked notional and today's risk counters, reconciles them, and marks in-flight
agent runs ABANDONED.

## Starting the 60-day validation

1. Provider Management → `dhan`: enter client id and access token (stored encrypted), Test connection,
   set role **primary**, then **Sync instrument master**. A Dhan Data API subscription is required.
2. Provider Management → enable a real news provider (NSE and/or BSE announcements, Marketaux).
3. System Settings → Market calendar: add the official NSE holiday list for every year the program
   spans and list the year in confirmed years. 2026 is seeded; **2027 must be added when NSE
   publishes it**, otherwise the engine will not trade in 2027.
4. Trading Universe: validate the active universe (symbols that fail eligibility are excluded at start).
5. Set `ADMIN_API_TOKEN`, start the stack, start the engine in `dhan` mode during market hours.
6. Open **60-Day Validation**. All critical readiness checks must be green (paper-only mode, DB,
   calendar, engine running on Dhan data, fresh feed, mapped symbols, real news provider available,
   single non-experimental strategy, clean reconciliation, kill switch off, sane risk limits).
7. Click **Start validation**. Day 1 is the IST date of that click.

During the program:

- Calendar days and NSE trading sessions are counted separately; days without a session simply have
  no trades.
- A daily report is generated automatically at each session close for eligible sessions; you can also
  generate one for any date.
- Config or strategy changes create new versions and are listed in the program status as
  "parameter changes during program".
- Milestones (days 1–10, 11–20, 21–30, 31–45, 46–60) are shown with their goals.

At the end, **Generate final report** evaluates: sample size, positive expectancy with a 95% CI above
zero, profit factor > 1.5, drawdown ≤ 10%, profitability in ≥ 2 regimes with ≥ 20 trades each, no
CRITICAL events, program length, plus manual items (recovery drills, SEBI/NSE review, broker
approval/Algo-ID, human sign-off). **Live trading remains disabled regardless of the outcome.**

Expect a small sample. At up to 8 trades/day and ~40 sessions, the maximum is ~320 trades; realistic
counts are far lower because most candidates are rejected. The report states the actual sample and
its confidence intervals.

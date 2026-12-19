"""Validate historical 1-minute CSV files and copy them into data/historical/.

    python scripts/import_csv.py path/to/RELIANCE.csv path/to/INFY.csv
    python scripts/import_csv.py combined.csv          # file with a `symbol` column
    python scripts/import_csv.py --load-db data/historical/*.csv   # also insert into market_candles

Prints a data-quality report (duplicates, invalid rows, outside-session rows, missing bars).
Missing bars are reported, never filled.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from sqlalchemy import select  # noqa: E402

from app.core.clock import as_db, lenient_calendar  # noqa: E402
from app.database.models import MarketCandle, Stock  # noqa: E402
from app.database.session import db_session, init_db  # noqa: E402
from app.market_data.csv_provider import read_candle_csv  # noqa: E402
from app.market_data.validation import clean_candles  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="+")
    ap.add_argument("--load-db", action="store_true")
    ap.add_argument("--out", default=str(ROOT / "data" / "historical"))
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    cal = lenient_calendar()
    if a.load_db:
        init_db()
    for f in a.files:
        for sym, df in read_candle_csv(Path(f)).items():
            clean, rep = clean_candles(df, cal)
            print(f"{sym}: {rep.to_dict()}")
            ist = clean.copy()
            ist.index = ist.index.tz_convert("Asia/Kolkata")
            ist.index.name = "timestamp"
            ist.to_csv(out / f"{sym}.csv")
            if a.load_db:
                with db_session() as s:
                    sid = s.scalar(select(Stock.id).where(Stock.symbol == sym))
                    if sid is None:
                        st = Stock(symbol=sym, name=sym)
                        s.add(st)
                        s.flush()
                        sid = st.id
                    existing = set(s.scalars(select(MarketCandle.ts).where(MarketCandle.stock_id == sid,
                                                                          MarketCandle.timeframe == "1m")))
                    n = 0
                    for ts, r in clean.iterrows():
                        t = as_db(ts.to_pydatetime())
                        if t in existing:
                            continue
                        s.add(MarketCandle(stock_id=sid, timeframe="1m", ts=t, open=r["open"], high=r["high"],
                                           low=r["low"], close=r["close"], volume=int(r["volume"]), source="csv"))
                        n += 1
                print(f"  inserted {n} candles into market_candles")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

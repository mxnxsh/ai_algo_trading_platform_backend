Place historical 1-minute candles here, one file per symbol: `RELIANCE.csv`, `NIFTY50.csv`, ...

Columns: `timestamp,open,high,low,close,volume` (optional `bid,ask`). Naive timestamps = Asia/Kolkata.
Validate with `python scripts/import_csv.py <files>`. Files here are git-ignored (data licensing).

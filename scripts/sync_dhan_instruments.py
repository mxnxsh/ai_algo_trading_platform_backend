"""Fill stocks.dhan_security_id from Dhan's official instrument master.

    python scripts/sync_dhan_instruments.py            # download from images.dhan.co
    python scripts/sync_dhan_instruments.py --file api-scrip-master.csv

No credentials are needed for the public instrument master file.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import httpx  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app.database.models import Stock  # noqa: E402
from app.database.session import db_session, init_db  # noqa: E402
from app.market_data.dhan import SCRIP_MASTER_URL, load_scrip_master_nse_equity  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", help="local copy of api-scrip-master.csv")
    args = ap.parse_args()
    text = Path(args.file).read_text(encoding="utf-8") if args.file else httpx.get(SCRIP_MASTER_URL, timeout=60).text
    init_db()
    with db_session() as s:
        stocks = s.scalars(select(Stock)).all()
        mapping = load_scrip_master_nse_equity(text, [x.symbol for x in stocks])
        for st in stocks:
            if st.symbol in mapping:
                st.dhan_security_id, st.dhan_segment = mapping[st.symbol]
        missing = [x.symbol for x in stocks if x.symbol not in mapping]
    print(f"mapped {len(mapping)} symbols; unmapped: {missing or 'none'}")
    return 0 if not missing else 1


if __name__ == "__main__":
    raise SystemExit(main())

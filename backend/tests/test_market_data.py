from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from app.market_data.base import DataSource, Tick
from app.market_data.candles import CandleAggregator, resample_5m
from app.market_data.csv_provider import CsvHistoricalProvider, read_candle_csv
from app.market_data.dhan import FULL, TICKER, load_scrip_master_nse_equity, parse_packet
from app.market_data.validation import clean_candles, is_stale, validate_tick_timestamp

T0 = datetime(2026, 12, 18, 3, 45, tzinfo=UTC)  # 09:15 IST


def tick(sec, px, vol=10):
    return Tick("X", T0 + timedelta(seconds=sec), px, volume=vol, source=DataSource.MOCK)


def test_aggregator_builds_bars_and_drops_late_ticks():
    agg = CandleAggregator()
    assert agg.on_tick(tick(1, 100)) == []
    agg.on_tick(tick(20, 101))
    agg.on_tick(tick(40, 99))
    out = agg.on_tick(tick(61, 100.5))
    assert len(out) == 1
    b = out[0]
    assert (b.open, b.high, b.low, b.close, b.volume) == (100, 101, 99, 99, 30)
    assert agg.on_tick(tick(30, 150)) == []  # late tick for a closed bar
    assert agg.late_ticks == 1
    flushed = agg.flush_until(T0 + timedelta(minutes=2))
    assert len(flushed) == 1 and flushed[0].close == 100.5


def test_aggregator_cumulative_volume():
    agg = CandleAggregator()
    agg.on_tick(Tick("X", T0, 100, cum_volume=1000))
    agg.on_tick(Tick("X", T0 + timedelta(seconds=5), 100, cum_volume=1300))
    bar = agg.flush_until(T0 + timedelta(minutes=1))[0]
    assert bar.volume == 300


def _df(n=30, start=T0):
    idx = pd.date_range(start, periods=n, freq="1min")
    c = pd.Series(range(100, 100 + n), index=idx, dtype=float)
    return pd.DataFrame({"open": c - 0.5, "high": c + 1, "low": c - 1, "close": c, "volume": 1000}, index=idx)


def test_resample_5m_alignment_and_availability():
    m5 = resample_5m(_df(12))
    first = m5.index[0].tz_convert("Asia/Kolkata")
    assert (first.hour, first.minute) == (9, 15)
    assert m5["available_at"].iloc[0] == m5.index[0] + pd.Timedelta(minutes=5)
    assert m5["n_bars"].tolist() == [5, 5, 2]
    assert m5["close"].iloc[0] == 104  # close of 09:19 bar


def test_clean_candles_dedupes_and_rejects_bad_rows():
    df = _df(10)
    df = pd.concat([df, df.iloc[[3]]])                     # duplicate
    df.iloc[5, df.columns.get_loc("high")] = 0.1          # high < close
    df = df.drop(df.index[7])                             # gap
    out, rep = clean_candles(df)
    assert rep.duplicates_removed == 1
    assert rep.invalid_ohlc_removed == 1
    assert rep.missing_bars == 2
    assert out.index.is_monotonic_increasing


def test_clean_candles_removes_outside_session():
    df = _df(5, start=datetime(2026, 12, 18, 10, 30, tzinfo=UTC))  # 16:00 IST
    out, rep = clean_candles(df)
    assert out.empty and rep.outside_session_removed == 5


def test_staleness_and_timestamp_validation():
    now = T0
    assert is_stale(None, now, 60)
    assert is_stale(now - timedelta(seconds=120), now, 60)
    assert not is_stale(now - timedelta(seconds=30), now, 60)
    assert validate_tick_timestamp(now + timedelta(seconds=30), now) == "timestamp_in_future"
    assert validate_tick_timestamp(now - timedelta(minutes=10), now) == "timestamp_too_old"
    assert validate_tick_timestamp(now, now) is None


def test_csv_import_naive_timestamps_are_ist(tmp_path):
    p = tmp_path / "ABC.csv"
    p.write_text("timestamp,open,high,low,close,volume\n2026-12-18 09:15:00,10,11,9,10.5,100\n"
                 "2026-12-18 09:16:00,10.5,11,10,10.8,200\n")
    frames = read_candle_csv(p)
    ts = frames["ABC"].index[0]
    assert ts.tz_convert("Asia/Kolkata").hour == 9 and ts.tz_convert("Asia/Kolkata").minute == 15
    prov = CsvHistoricalProvider(tmp_path)
    assert prov.available_symbols() == ["ABC"]
    df = prov.get_candles("ABC", ts.date(), ts.date())
    assert len(df) == 2


def test_csv_missing_columns(tmp_path):
    p = tmp_path / "BAD.csv"
    p.write_text("timestamp,open,close\n2026-12-18 09:15:00,1,2\n")
    with pytest.raises(ValueError):
        read_candle_csv(p)


def test_dhan_packet_parsing():
    ltt_ist_epoch = int(datetime(2026, 12, 18, 9, 20, tzinfo=UTC).timestamp())  # IST wall clock as epoch
    raw = TICKER.pack(2, 16, 1, 2885, 1450.5, ltt_ist_epoch)
    p = parse_packet(raw, ist_epoch=True)
    assert p["type"] == "ticker" and p["segment"] == "NSE_EQ" and p["security_id"] == "2885"
    assert p["ltt"] == datetime(2026, 12, 18, 3, 50, tzinfo=UTC)
    depth = b"".join(__import__("struct").pack("<IIHHff", 100, 200, 3, 4, 1450.4, 1450.6) for _ in range(5))
    full = FULL.pack(8, 162, 1, 2885, 1450.5, 10, ltt_ist_epoch, 1449.0, 50000, 1, 2, 0, 0, 0,
                     1440.0, 1445.0, 1455.0, 1438.0, depth)
    f = parse_packet(full)
    assert f["type"] == "full" and abs(f["bid"] - 1450.4) < 1e-3 and abs(f["ask"] - 1450.6) < 1e-3
    assert f["volume"] == 50000
    disc = __import__("struct").pack("<BHBIH", 50, 10, 0, 0, 807)
    d = parse_packet(disc)
    assert d["type"] == "disconnect" and d["code"] == 807


def test_scrip_master_mapping():
    csv_text = ("SEM_EXM_EXCH_ID,SEM_SEGMENT,SEM_SMST_SECURITY_ID,SEM_TRADING_SYMBOL,SEM_SERIES\n"
                "NSE,E,1111,ABC,EQ\nNSE,E,2222,ABC,BE\nNSE,I,13,NIFTY,\nBSE,E,3333,ABC,A\n")
    m = load_scrip_master_nse_equity(csv_text, ["ABC", "NIFTY50", "MISSING"])
    assert m == {"ABC": ("1111", "NSE_EQ"), "NIFTY50": ("13", "IDX_I")}

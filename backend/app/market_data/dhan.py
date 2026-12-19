"""Dhan v2 market-data adapter (read-only).

Endpoints and packet layouts follow the official DhanHQ-py SDK (github.com/dhan-oss/DhanHQ-py):
  REST base           https://api.dhan.co/v2   headers: access-token, client-id
  Intraday candles    POST /charts/intraday  {securityId, exchangeSegment, instrument, interval, oi, fromDate, toDate}
  Quote snapshot      POST /marketfeed/quote {"NSE_EQ": [secId, ...]}
  Live feed           wss://api-feed.dhan.co?version=2&token=..&clientId=..&authType=2
                      subscribe JSON {"RequestCode": 21 (full), "InstrumentCount", "InstrumentList"}
  Instrument master   https://images.dhan.co/api-data/api-scrip-master.csv

This module has NO order placement. Order APIs are deliberately not wrapped.
Requires DHAN_CLIENT_ID / DHAN_ACCESS_TOKEN and an active Dhan Data API subscription.
"""
from __future__ import annotations

import asyncio
import json
import logging
import struct
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta

import httpx
import pandas as pd

from app.core.clock import IST, utcnow
from app.market_data.base import (
    BrokerDataProvider,
    DataSource,
    HistoricalDataProvider,
    MarketDataProvider,
    MarketEvent,
    ProviderStatus,
    Quote,
    Tick,
)

log = logging.getLogger(__name__)

API_BASE = "https://api.dhan.co/v2"
FEED_WSS = "wss://api-feed.dhan.co"
SCRIP_MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master.csv"
SEGMENT_CODES = {0: "IDX_I", 1: "NSE_EQ", 2: "NSE_FNO", 3: "NSE_CURRENCY", 4: "BSE_EQ", 5: "MCX_COMM",
                 7: "BSE_CURRENCY", 8: "BSE_FNO"}
DISCONNECT_REASONS = {805: "too many websocket connections", 806: "data API subscription required",
                      807: "access token expired", 808: "invalid client id", 809: "authentication failed"}
FATAL_DISCONNECTS = {806, 807, 808, 809}


class DhanAuthError(RuntimeError):
    pass


def _headers(client_id: str, token: str) -> dict:
    return {"access-token": token, "client-id": client_id, "Content-Type": "application/json",
            "Accept": "application/json"}


def _ltt_to_utc(epoch: int, ist_epoch: bool) -> datetime:
    dt = datetime.fromtimestamp(epoch, UTC)
    # Dhan's feed LTT is commonly an IST wall-clock epoch. Configurable; verify on your account.
    return dt - timedelta(hours=5, minutes=30) if ist_epoch else dt


# ------------------------------------------------------------------ binary packet parsing
HEADER = struct.Struct("<BHBI")  # response code, message length, exchange segment, security id
TICKER = struct.Struct("<BHBIfI")
QUOTE = struct.Struct("<BHBIfHIfIIIffff")
FULL = struct.Struct("<BHBIfHIfIIIIIIffff100s")
DEPTH = struct.Struct("<IIHHff")
DISCONNECT = struct.Struct("<BHBIH")


def parse_packet(data: bytes, ist_epoch: bool = True) -> dict | None:
    if len(data) < HEADER.size:
        return None
    code = data[0]
    if code == 2 and len(data) >= TICKER.size:
        _, _, seg, sid, ltp, ltt = TICKER.unpack_from(data)
        return {"type": "ticker", "segment": SEGMENT_CODES.get(seg, str(seg)), "security_id": str(sid),
                "ltp": float(ltp), "ltt": _ltt_to_utc(ltt, ist_epoch)}
    if code == 4 and len(data) >= QUOTE.size:
        v = QUOTE.unpack_from(data)
        return {"type": "quote", "segment": SEGMENT_CODES.get(v[2], str(v[2])), "security_id": str(v[3]),
                "ltp": float(v[4]), "ltq": v[5], "ltt": _ltt_to_utc(v[6], ist_epoch), "atp": float(v[7]),
                "volume": int(v[8]), "open": float(v[11]), "close": float(v[12]), "high": float(v[13]),
                "low": float(v[14])}
    if code == 8 and len(data) >= FULL.size:
        v = FULL.unpack_from(data)
        depth_raw = v[18]
        best = DEPTH.unpack_from(depth_raw, 0)
        return {"type": "full", "segment": SEGMENT_CODES.get(v[2], str(v[2])), "security_id": str(v[3]),
                "ltp": float(v[4]), "ltq": v[5], "ltt": _ltt_to_utc(v[6], ist_epoch), "atp": float(v[7]),
                "volume": int(v[8]), "open": float(v[14]), "close": float(v[15]), "high": float(v[16]),
                "low": float(v[17]), "bid_qty": int(best[0]), "ask_qty": int(best[1]),
                "bid": float(best[4]) or None, "ask": float(best[5]) or None}
    if code == 50 and len(data) >= DISCONNECT.size:
        reason = DISCONNECT.unpack_from(data)[4]
        return {"type": "disconnect", "code": reason, "reason": DISCONNECT_REASONS.get(reason, "unknown")}
    return {"type": "other", "code": code}


# ------------------------------------------------------------------ REST
class DhanHistoricalProvider(HistoricalDataProvider):
    """1-minute candles via /charts/intraday, chunked by date range."""

    CHUNK_DAYS = 30

    def __init__(self, client_id: str, access_token: str, security_ids: dict[str, tuple[str, str]],
                 client: httpx.Client | None = None):
        self._client = client or httpx.Client(base_url=API_BASE, timeout=30.0)
        self._headers = _headers(client_id, access_token)
        self._client_id = client_id
        self.security_ids = security_ids  # symbol -> (security_id, segment)

    def _post(self, path: str, payload: dict) -> dict:
        r = self._client.post(path, headers=self._headers, content=json.dumps(payload))
        if r.status_code in (401, 403):
            raise DhanAuthError(f"Dhan auth failed ({r.status_code})")
        r.raise_for_status()
        return r.json()

    def get_candles(self, symbol: str, start: date, end: date, timeframe: str = "1m") -> pd.DataFrame:
        if symbol not in self.security_ids:
            raise KeyError(f"{symbol}: no Dhan security id. Run scripts/sync_dhan_instruments.py")
        sid, seg = self.security_ids[symbol]
        interval = {"1m": 1, "5m": 5, "15m": 15}[timeframe]
        frames = []
        cur = start
        while cur <= end:
            chunk_end = min(end, cur + timedelta(days=self.CHUNK_DAYS - 1))
            payload = {"securityId": sid, "exchangeSegment": seg,
                       "instrument": "INDEX" if seg == "IDX_I" else "EQUITY",
                       "interval": interval, "oi": False,
                       "fromDate": f"{cur.isoformat()} 09:15:00", "toDate": f"{chunk_end.isoformat()} 15:30:00"}
            data = self._post("/charts/intraday", payload)
            if data.get("timestamp"):
                df = pd.DataFrame({k: data[k] for k in ("open", "high", "low", "close", "volume")},
                                  index=pd.to_datetime(data["timestamp"], unit="s", utc=True))
                frames.append(df)
            cur = chunk_end + timedelta(days=1)
        if not frames:
            return pd.DataFrame(columns=["open", "high", "low", "close", "volume"],
                                index=pd.DatetimeIndex([], tz="UTC"))
        out = pd.concat(frames).sort_index()
        return out[~out.index.duplicated(keep="last")]


class DhanBrokerDataProvider(BrokerDataProvider):
    """Read-only account data. Not used for order placement."""

    def __init__(self, client_id: str, access_token: str):
        self._headers = _headers(client_id, access_token)

    async def _get(self, path: str):
        async with httpx.AsyncClient(base_url=API_BASE, timeout=15.0) as c:
            r = await c.get(path, headers=self._headers)
            if r.status_code in (401, 403):
                raise DhanAuthError("Dhan auth failed")
            r.raise_for_status()
            return r.json()

    async def get_funds(self) -> dict:
        return await self._get("/fundlimit")

    async def get_positions(self) -> list[dict]:
        return await self._get("/positions")


# ------------------------------------------------------------------ WebSocket feed
class DhanMarketDataProvider(MarketDataProvider):
    """Live feed with reconnect + backoff. Emits ticks with best bid/ask from Full packets."""

    def __init__(self, client_id: str, access_token: str, security_ids: dict[str, tuple[str, str]],
                 ist_epoch: bool = True, max_backoff: float = 60.0, connect=None):
        self.client_id = client_id
        self.access_token = access_token
        self.security_ids = security_ids
        self.by_sid = {(seg, sid): sym for sym, (sid, seg) in security_ids.items()}
        self.ist_epoch = ist_epoch
        self.max_backoff = max_backoff
        self.status = ProviderStatus(name="dhan", source=DataSource.DHAN)
        self._quotes: dict[str, Quote] = {}
        self._cum: dict[str, int] = {}
        self._symbols: list[str] = []
        self._running = False
        self._connect = connect  # injectable for tests

    async def connect(self, symbols: list[str]) -> None:
        missing = [s for s in symbols if s not in self.security_ids]
        if missing:
            self.status.details["unmapped_symbols"] = missing
        self._symbols = [s for s in symbols if s in self.security_ids]
        self._running = True

    def _url(self) -> str:
        return f"{FEED_WSS}?version=2&token={self.access_token}&clientId={self.client_id}&authType=2"

    def _subscribe_messages(self) -> list[str]:
        msgs = []
        inst = [{"ExchangeSegment": self.security_ids[s][1], "SecurityId": self.security_ids[s][0]}
                for s in self._symbols]
        for i in range(0, len(inst), 100):
            batch = inst[i:i + 100]
            msgs.append(json.dumps({"RequestCode": 21, "InstrumentCount": len(batch), "InstrumentList": batch}))
        return msgs

    async def stream(self) -> AsyncIterator[MarketEvent]:
        import websockets

        connect = self._connect or websockets.connect
        backoff = 1.0
        while self._running:
            try:
                async with connect(self._url(), ping_interval=10, close_timeout=5) as ws:
                    for m in self._subscribe_messages():
                        await ws.send(m)
                    self.status.connected = True
                    self.status.authenticated = True
                    self.status.last_error = None
                    backoff = 1.0
                    async for raw in ws:
                        if not self._running:
                            break
                        if not isinstance(raw, (bytes, bytearray)):
                            continue
                        pkt = parse_packet(bytes(raw), self.ist_epoch)
                        if pkt is None:
                            continue
                        if pkt["type"] == "disconnect":
                            self.status.last_error = f"server disconnect {pkt['code']}: {pkt['reason']}"
                            if pkt["code"] in FATAL_DISCONNECTS:
                                self.status.authenticated = False
                                self._running = False
                            break
                        ev = self._to_event(pkt)
                        if ev is not None:
                            yield ev
            except asyncio.CancelledError:
                raise
            except Exception as e:  # network errors, handshake failures
                self.status.last_error = f"{type(e).__name__}: {e}"[:300]
                log.warning("dhan feed error: %s", self.status.last_error)
            self.status.connected = False
            if not self._running:
                break
            self.status.reconnects += 1
            await asyncio.sleep(backoff)
            backoff = min(self.max_backoff, backoff * 2)
        self.status.connected = False

    def _to_event(self, pkt: dict) -> MarketEvent | None:
        sym = self.by_sid.get((pkt.get("segment"), pkt.get("security_id")))
        if sym is None or pkt["type"] not in ("ticker", "quote", "full"):
            return None
        now = utcnow()
        self.status.last_message_at = now
        cum = pkt.get("volume")
        prev = self._cum.get(sym)
        inc = max(0, cum - prev) if (cum is not None and prev is not None) else 0
        if cum is not None:
            self._cum[sym] = cum
        tick = Tick(sym, pkt["ltt"], pkt["ltp"], volume=inc, cum_volume=None, bid=pkt.get("bid"),
                    ask=pkt.get("ask"), bid_qty=pkt.get("bid_qty"), ask_qty=pkt.get("ask_qty"),
                    received_at=now, source=DataSource.DHAN)
        self._quotes[sym] = Quote(sym, now, tick.ltp, tick.bid, tick.ask, tick.bid_qty, tick.ask_qty, DataSource.DHAN)
        return MarketEvent("tick", tick=tick)

    def latest_quote(self, symbol: str) -> Quote | None:
        return self._quotes.get(symbol)

    async def close(self) -> None:
        self._running = False


def load_scrip_master_nse_equity(csv_text: str, symbols: list[str]) -> dict[str, tuple[str, str]]:
    """Map NSE equity trading symbols (and NIFTY 50 index) to (security_id, segment)."""
    import io

    df = pd.read_csv(io.StringIO(csv_text), low_memory=False)
    cols = {c.upper(): c for c in df.columns}
    exch, seg = cols.get("SEM_EXM_EXCH_ID"), cols.get("SEM_SEGMENT")
    sym_col, sid_col = cols.get("SEM_TRADING_SYMBOL"), cols.get("SEM_SMST_SECURITY_ID")
    series = cols.get("SEM_SERIES")
    if not all([exch, seg, sym_col, sid_col]):
        raise ValueError("unexpected scrip master format")
    out: dict[str, tuple[str, str]] = {}
    nse = df[df[exch] == "NSE"]
    eq = nse[nse[seg] == "E"]
    if series:
        eq = eq[eq[series] == "EQ"]
    for s in symbols:
        if s == "NIFTY50":
            idx = nse[(nse[seg] == "I") & (nse[sym_col].astype(str).str.upper().isin(["NIFTY", "NIFTY 50"]))]
            if not idx.empty:
                out[s] = (str(idx.iloc[0][sid_col]), "IDX_I")
            continue
        m = eq[eq[sym_col].astype(str).str.upper() == s]
        if not m.empty:
            out[s] = (str(m.iloc[0][sid_col]), "NSE_EQ")
    return out


__all__ = ["DhanHistoricalProvider", "DhanMarketDataProvider", "DhanBrokerDataProvider", "parse_packet",
           "load_scrip_master_nse_equity", "IST"]

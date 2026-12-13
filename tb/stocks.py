"""US stock market module (data from Alpaca, paper trading only).

Stocks reuse the whole team (Lab, paper trader, risk manager, auditor, scoreboard, Telegram).
Differences from crypto, handled here:
  * daily candles (stored with exchange='alpaca'), ~252 trading days a year
  * the market is only open ~3:30am-10am NZ time on weekdays -> trades only happen while open
  * commission-free, but small regulatory fees + spread -> modest costs
  * market mood = SPY (S&P 500 ETF) trend instead of BTC
Keys: ALPACA_KEY_ID / ALPACA_SECRET_KEY in .env (paper account)."""
import os
import time
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests

from .storage import Store, now_ms

EXCHANGE = "alpaca"
DATA_URL = "https://data.alpaca.markets/v2"
PAPER_URL = "https://paper-api.alpaca.markets/v2"
DAY = 86_400_000


def enabled():
    return bool(os.environ.get("ALPACA_KEY_ID") and os.environ.get("ALPACA_SECRET_KEY"))


def _headers():
    return {"APCA-API-KEY-ID": os.environ["ALPACA_KEY_ID"], "APCA-API-SECRET-KEY": os.environ["ALPACA_SECRET_KEY"]}


def _get(url, params=None, tries=3):
    """GET from Alpaca. Connection hiccups (timeouts, dropped connections) are retried with a short wait
    before giving up: they were showing up as repeated 'ConnectTimeout' warnings."""
    for k in range(tries):
        try:
            r = requests.get(url, headers=_headers(), params=params, timeout=(10, 60))
            r.raise_for_status()
            return r.json()
        except (requests.ConnectionError, requests.Timeout):
            if k == tries - 1:
                raise
            time.sleep(3 * (k + 1))


_bad: set[str] = set()      # symbols Alpaca doesn't recognise (renamed / delisted): skipped, logged once


def symbols(cfg):
    return [s for s in cfg.get("stocks", {}).get("symbols", []) if s not in _bad]


def hourly_symbols(cfg):
    """Liquid stocks/ETFs that ALSO get hourly strategies (more trades -> faster track records)."""
    h = cfg.get("stocks", {}).get("hourly") or {}
    if not h.get("enabled", True):
        return []
    return [s for s in h.get("symbols", []) if s not in _bad]


def _safe_fetch(store, syms, start, timeframe="1Day"):
    """fetch_bars for a batch; if Alpaca rejects the batch, retry one by one and skip bad symbols."""
    try:
        return fetch_bars(syms, start, timeframe=timeframe)
    except requests.HTTPError:
        if len(syms) == 1:
            _bad.add(syms[0])
            store.event("warn", "stocks", f"{syms[0]}: Alpaca doesn't recognise this symbol (renamed or delisted?): skipping it")
            return {}
        out = {}
        for s in syms:
            out.update(_safe_fetch(store, [s], start, timeframe))
        return out


# ------------------------------------------------------------------ clock
_clock = {"t": 0, "v": None}


def market_clock():
    """{'is_open': bool, 'next_open': iso, 'next_close': iso} cached for 60s."""
    if time.time() - _clock["t"] > 60:
        try:
            _clock["v"] = _get(f"{PAPER_URL}/clock")
        except Exception:
            pass
        _clock["t"] = time.time()
    return _clock["v"] or {"is_open": False}


def market_open() -> bool:
    return bool(market_clock().get("is_open"))


# ------------------------------------------------------------------ bars
def fetch_bars(syms, start: datetime, end: datetime | None = None, timeframe="1Day"):
    """Historical bars for many symbols. Tries the full-market (SIP) feed first, which the free
    plan allows for data older than ~15 minutes; falls back to the IEX feed."""
    out = {}
    for feed in ("sip", "iex"):
        try:
            params = {"symbols": ",".join(syms), "timeframe": timeframe, "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                      "limit": 10000, "adjustment": "all", "feed": feed}
            if end is None and feed == "sip":
                end = datetime.now(timezone.utc) - timedelta(minutes=20)
            if end is not None:
                if start >= end:
                    return {}
                params["end"] = end.strftime("%Y-%m-%dT%H:%M:%SZ")
            out = {}
            while True:
                d = _get(f"{DATA_URL}/stocks/bars", params)
                for sym, bars in (d.get("bars") or {}).items():
                    out.setdefault(sym, []).extend(bars)
                if not d.get("next_page_token"):
                    break
                params["page_token"] = d["next_page_token"]
            return out
        except requests.HTTPError as e:
            if feed == "iex" or e.response is None or e.response.status_code not in (400, 401, 403, 422):
                raise
    return out


def _rows(bars):
    return [(int(pd.Timestamp(b["t"]).timestamp() * 1000), b["o"], b["h"], b["l"], b["c"], b["v"]) for b in bars]


def backfill_stocks(store: Store, cfg):
    scfg = cfg["stocks"]
    now = datetime.now(timezone.utc)
    starts = {}
    for s in symbols(cfg):
        last = store.last_candle_ts(EXCHANGE, s, "1d")
        start = (datetime.fromtimestamp(last / 1000, timezone.utc) + timedelta(days=1)) if last else \
            now - timedelta(days=scfg.get("history_days", 3650))
        if start < now - timedelta(hours=2):          # already up to date -> nothing to ask for
            starts[s] = start
    if not starts:
        return 0
    syms = list(starts)
    total = 0
    for i in range(0, len(syms), 25):                         # batch symbols per request
        chunk = syms[i:i + 25]
        bars = _safe_fetch(store, chunk, min(starts[s] for s in chunk))
        for s, b in bars.items():
            total += store.upsert_candles(EXCHANGE, s, "1d", _rows(b))
    if total:
        store.event("info", "stocks", f"Stock history: +{total} daily candles for {len(syms)} symbols")
    return total


_ET = None


def _regular_hours(bars):
    """Keep only bars that start between 9:00 and 15:00 New York time (the regular session's hours)."""
    global _ET
    if _ET is None:
        from zoneinfo import ZoneInfo
        _ET = ZoneInfo("America/New_York")
    out = []
    for b in bars:
        t = pd.Timestamp(b["t"]).tz_convert(_ET)
        if t.weekday() < 5 and 9 <= t.hour <= 15:
            out.append(b)
    return out


def backfill_stocks_1h(store: Store, cfg):
    """Hourly history for the hourly list (default ~3 years)."""
    days = (cfg["stocks"].get("hourly") or {}).get("history_days", 1095)
    now = datetime.now(timezone.utc)
    starts = {}
    for s in hourly_symbols(cfg):
        last = store.last_candle_ts(EXCHANGE, s, "1h")
        start = (datetime.fromtimestamp(last / 1000, timezone.utc) + timedelta(hours=1)) if last else now - timedelta(days=days)
        if start < now - timedelta(hours=2):
            starts[s] = start
    total = 0
    syms = list(starts)
    for i in range(0, len(syms), 10):
        chunk = syms[i:i + 10]
        for sym, b in _safe_fetch(store, chunk, min(starts[x] for x in chunk), timeframe="1Hour").items():
            total += store.upsert_candles(EXCHANGE, sym, "1h", _rows(_regular_hours(b)))
    if total:
        store.event("info", "stocks", f"Hourly stock history: +{total} candles for {len(syms)} symbols")
    return total


def update_hourly(store: Store, cfg):
    syms = hourly_symbols(cfg)
    since = datetime.now(timezone.utc) - timedelta(days=3)
    for i in range(0, len(syms), 25):
        for sym, b in _safe_fetch(store, syms[i:i + 25], since, timeframe="1Hour").items():
            store.upsert_candles(EXCHANGE, sym, "1h", _rows(_regular_hours(b)))


def update_prices(store: Store, cfg):
    """Latest trade price for every stock (IEX feed: free, real-time) + today's bar."""
    syms = symbols(cfg)
    for i in range(0, len(syms), 50):
        chunk = syms[i:i + 50]
        try:
            d = _get(f"{DATA_URL}/stocks/trades/latest", {"symbols": ",".join(chunk), "feed": "iex"})
        except requests.HTTPError:
            d = {"trades": {}}
            for s in chunk:
                try:
                    d["trades"].update(_get(f"{DATA_URL}/stocks/trades/latest", {"symbols": s, "feed": "iex"}).get("trades") or {})
                except requests.HTTPError:
                    _bad.add(s)
                    store.event("warn", "stocks", f"{s}: no live price from Alpaca (renamed or delisted?): skipping it")
        for s, t in (d.get("trades") or {}).items():
            store.set_ticker(EXCHANGE, s, float(t["p"]))
    today = datetime.now(timezone.utc) - timedelta(days=4)
    for i in range(0, len(symbols(cfg)), 50):
        for s, b in _safe_fetch(store, symbols(cfg)[i:i + 50], today).items():
            store.upsert_candles(EXCHANGE, s, "1d", _rows(b))


def record_stocks_forever(store: Store, cfg):
    if not enabled():
        store.event("info", "stocks", "Stock module idle: add ALPACA_KEY_ID / ALPACA_SECRET_KEY to .env")
        while True:
            store.heartbeat("stocks", {"enabled": False})
            time.sleep(300)
    store.event("info", "stocks", "Stock recorder started")
    last_backfill = 0.0
    failures = 0
    while True:
        if time.time() - last_backfill > 6 * 3600:
            last_backfill = time.time()                 # retry history at most every 6h, even on failure
            try:
                backfill_stocks(store, cfg)
            except Exception as e:
                store.event("warn", "stocks", f"history: {type(e).__name__}: {e}"[:300])
            try:
                backfill_stocks_1h(store, cfg)
            except Exception as e:
                store.event("warn", "stocks", f"hourly history: {type(e).__name__}: {e}"[:300])
        try:
            is_open = market_open()
            if is_open or time.time() % 1800 < 60:            # every minute when open, every 30 min otherwise
                update_prices(store, cfg)
            if (is_open and time.time() % 300 < 60) or time.time() % 1800 < 60:   # hourly bars every 5 min when open
                update_hourly(store, cfg)
            store.heartbeat("stocks", {"open": is_open, "symbols": len(symbols(cfg))})
            failures = 0
        except Exception as e:
            failures += 1
            if failures in (1, 5, 20) or failures % 60 == 0:
                store.event("warn", "stocks", f"prices: {type(e).__name__}: {e}"[:300])
            time.sleep(min(300, 30 * 2 ** min(failures, 3)))
            continue
        time.sleep(60)


# ------------------------------------------------------------------ features
_cache = {}
STOCK_LOOKBACKS = (63, 126, 252)        # 3, 6, 12 months of trading days


def stock_cross_section(store: Store, cfg):
    syms = symbols(cfg)
    key = (tuple(syms), store.last_candle_ts(EXCHANGE, "SPY", "1d"))
    if key in _cache:
        return _cache[key]
    q = "SELECT symbol, ts, close FROM candles WHERE exchange=? AND timeframe='1d' AND symbol IN (%s)" % ",".join("?" * len(syms))
    wide = store.query(q, (EXCHANGE, *syms)).pivot_table(index="ts", columns="symbol", values="close").sort_index()
    ranks = {lb: (wide / wide.shift(lb) - 1).rank(axis=1, ascending=False, method="min") for lb in STOCK_LOOKBACKS}
    spy = wide.get("SPY")
    mkt_up = (spy > spy.rolling(200).mean()).astype(float) if spy is not None else pd.Series(1.0, index=wide.index)
    _cache.clear()
    _cache[key] = (ranks, mkt_up)
    return _cache[key]


def load_stock(store: Store, cfg, symbol, limit=None, tf="1d") -> pd.DataFrame:
    df = store.candles(EXCHANGE, symbol, tf, limit=limit)
    if df.empty:
        return df
    ranks, mkt_up = stock_cross_section(store, cfg)
    if tf == "1d":
        for lb in STOCK_LOOKBACKS:
            col = ranks[lb][symbol] if symbol in ranks[lb] else None
            df[f"rs_{lb}"] = col.reindex(df["ts"]).to_numpy() if col is not None else float("nan")
        df["mkt_up"] = mkt_up.reindex(df["ts"]).to_numpy()
    else:
        # hourly bars get YESTERDAY's daily features (a daily bar includes that day's close: no peeking)
        daily = pd.DataFrame({"mkt_up": mkt_up})
        for lb in STOCK_LOOKBACKS:
            daily[f"rs_{lb}"] = ranks[lb][symbol] if symbol in ranks[lb] else float("nan")
        daily = daily.reset_index().rename(columns={daily.index.name or "index": "ts"})
        daily["ts"] = daily["ts"].astype("int64") + 86_400_000
        m = pd.merge_asof(df[["ts"]].reset_index(drop=True), daily.sort_values("ts"), on="ts", direction="backward")
        for c in ["mkt_up"] + [f"rs_{lb}" for lb in STOCK_LOOKBACKS]:
            df[c] = m[c].to_numpy()
    df["btc_up"] = df["mkt_up"]          # strategies written for crypto read this name
    df["funding"] = float("nan")
    df["fng"] = float("nan")
    return df


def is_stock(symbol: str) -> bool:
    return "/" not in symbol


def exchange_for(cfg, symbol: str) -> str:
    return EXCHANGE if is_stock(symbol) else cfg["exchange"]

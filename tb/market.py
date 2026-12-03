"""Recorder: keeps the system's own database filled with market data for every coin
in the universe. Self-heals gaps after outages and refreshes the coin list weekly."""
import time

import ccxt

from .config import TF_MS
from .storage import Store, now_ms
from .universe import active_symbols, refresh_universe


def make_exchange(cfg, futures=False):
    name = cfg.get("futures_exchange", "binanceusdm") if futures else cfg["exchange"]
    return getattr(ccxt, name)({"enableRateLimit": True, "timeout": 20_000})


def backfill(store: Store, cfg, ex=None, symbols=None, timeframes=None, quiet=False):
    ex = ex or make_exchange(cfg)
    for sym in symbols or active_symbols(store, cfg):
        for tf in timeframes or (["1m", "1h"] if sym in cfg["minute_symbols"] else ["1h"]):
            days = cfg["backfill_days_1m"] if tf == "1m" else cfg["backfill_days"]
            last = store.last_candle_ts(cfg["exchange"], sym, tf)
            since = (last + TF_MS[tf]) if last else now_ms() - days * 86_400_000
            total = 0
            while since < now_ms() - TF_MS[tf]:
                rows = ex.fetch_ohlcv(sym, tf, since=since, limit=1000)
                if not rows:
                    break
                total += store.upsert_candles(cfg["exchange"], sym, tf, rows)
                since = rows[-1][0] + TF_MS[tf]
            if total or not quiet:
                print(f"[backfill] {sym} {tf}: {total} new candles", flush=True)
                store.event("info", "backfill", f"{sym} {tf}: +{total} candles")


def update_funding(store: Store, cfg, fex, symbols):
    """Funding rates from perpetual futures (read-only public data). Skips quietly if unavailable."""
    try:
        fex.load_markets()
    except Exception as e:
        store.event("warn", "funding", f"Futures data unavailable: {type(e).__name__}")
        return
    for sym in symbols:
        perp = f"{sym}:USDT"
        if perp not in fex.markets:
            continue
        try:
            last = store.last_funding_ts(cfg["exchange"], sym)
            since = (last + 1) if last else now_ms() - cfg["backfill_days"] * 86_400_000
            while since < now_ms() - 3_600_000:
                rows = fex.fetch_funding_rate_history(perp, since=since, limit=1000)
                if not rows:
                    break
                store.upsert_funding(cfg["exchange"], sym, [(r["timestamp"], r["fundingRate"]) for r in rows])
                since = rows[-1]["timestamp"] + 1
                if len(rows) < 1000:
                    break
        except Exception as e:
            store.event("warn", "funding", f"{sym}: {type(e).__name__}: {e}"[:300])


def record_forever(store: Store, cfg):
    ex, fex = make_exchange(cfg), make_exchange(cfg, futures=True)
    ex.load_markets()
    store.event("info", "recorder", "Recorder started")
    last_hourly = last_funding = last_universe_check = 0.0
    failures = 0
    while True:
        t0 = time.time()
        try:
            # weekly coin-list refresh (checked every 6h) + backfill any new coins
            if t0 - last_universe_check > 6 * 3600:
                if store.universe_age_days() >= cfg["universe"]["refresh_days"]:
                    try:
                        refresh_universe(store, cfg, ex)
                    except Exception as e:
                        store.event("warn", "universe", f"Refresh failed, keeping old list: {e}"[:300])
                backfill(store, cfg, ex, quiet=True)
                last_universe_check = t0
            symbols = active_symbols(store, cfg)

            # 1-minute detail for the headline coins, every poll
            for sym in cfg["minute_symbols"]:
                last = store.last_candle_ts(cfg["exchange"], sym, "1m") or 0
                if now_ms() - last > 5 * TF_MS["1m"]:
                    backfill(store, cfg, ex, [sym], ["1m"], quiet=True)
                store.upsert_candles(cfg["exchange"], sym, "1m", ex.fetch_ohlcv(sym, "1m", limit=3))

            # hourly candles for every coin, once a minute
            if t0 - last_hourly > 60:
                for sym in symbols:
                    last = store.last_candle_ts(cfg["exchange"], sym, "1h") or 0
                    if now_ms() - last > 5 * TF_MS["1h"]:
                        backfill(store, cfg, ex, [sym], ["1h"], quiet=True)
                    store.upsert_candles(cfg["exchange"], sym, "1h", ex.fetch_ohlcv(sym, "1h", limit=3))
                last_hourly = t0

            # live prices for all coins in one request
            for sym, t in ex.fetch_tickers(symbols).items():
                store.set_ticker(cfg["exchange"], sym, t.get("last"), t.get("bid"), t.get("ask"))

            if t0 - last_funding > 3600:
                update_funding(store, cfg, fex, symbols)
                last_funding = t0

            store.heartbeat("recorder", {"coins": len(symbols)})
            failures = 0
        except Exception as e:  # network blips, rate limits, exchange maintenance
            failures += 1
            store.event("warn", "recorder", f"{type(e).__name__}: {e}"[:500])
            time.sleep(min(300, 5 * 2 ** min(failures, 6)))
            continue
        time.sleep(max(0.0, cfg["recorder"]["poll_seconds"] - (time.time() - t0)))

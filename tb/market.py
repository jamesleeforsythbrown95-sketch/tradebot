"""Recorder: backfills history and records the live feed into the system's own database."""
import time

import ccxt

from .config import TF_MS
from .storage import Store, now_ms


def make_exchange(cfg):
    ex = getattr(ccxt, cfg["exchange"])({"enableRateLimit": True, "timeout": 20_000})
    return ex


def backfill(store: Store, cfg, ex=None, symbols=None, timeframes=None):
    ex = ex or make_exchange(cfg)
    for sym in symbols or cfg["symbols"]:
        for tf in timeframes or cfg["timeframes"]:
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
                print(f"\r[backfill] {sym} {tf}: {total} candles", end="", flush=True)
            print(f"\r[backfill] {sym} {tf}: {total} new candles          ")
            store.event("info", "backfill", f"{sym} {tf}: +{total} candles")


def record_forever(store: Store, cfg):
    """Poll the exchange every few seconds; upsert recent candles + last price.
    Self-heals gaps (e.g. after a restart or outage) by backfilling from the last stored candle."""
    ex = make_exchange(cfg)
    backfill(store, cfg, ex)
    store.event("info", "recorder", "Recorder started")
    failures = 0
    while True:
        t0 = time.time()
        try:
            for sym in cfg["symbols"]:
                for tf in cfg["timeframes"]:
                    last = store.last_candle_ts(cfg["exchange"], sym, tf) or 0
                    if now_ms() - last > 5 * TF_MS[tf]:          # gap -> heal it
                        backfill(store, cfg, ex, [sym], [tf])
                    rows = ex.fetch_ohlcv(sym, tf, limit=3)
                    store.upsert_candles(cfg["exchange"], sym, tf, rows)
                t = ex.fetch_ticker(sym)
                store.set_ticker(cfg["exchange"], sym, t.get("last"), t.get("bid"), t.get("ask"))
            store.heartbeat("recorder", {"symbols": cfg["symbols"]})
            failures = 0
        except Exception as e:  # network blips, rate limits, exchange maintenance
            failures += 1
            store.event("warn", "recorder", f"{type(e).__name__}: {e}"[:500])
            time.sleep(min(300, 5 * 2 ** min(failures, 6)))
            continue
        time.sleep(max(0.0, cfg["recorder"]["poll_seconds"] - (time.time() - t0)))

"""Correlation Guard. Trades that move together are really ONE bet.

When BTC, ETH and SOL were bought at the same moment, that was one bet on "crypto bounces",
sized three times. This bot measures how closely assets have moved together over the last
~60 days (daily returns) and blocks a new buy if too many open trades already move with it."""
import time

import numpy as np
import pandas as pd

from .storage import Store, now_ms

_cache = {}


def _daily_closes(store: Store, cfg, symbol, days=70) -> pd.Series:
    key = (symbol, int(time.time() // 3600))
    if key in _cache:
        return _cache[key]
    since = now_ms() - days * 86_400_000
    if "/" in symbol:
        df = store.candles(cfg["exchange"], symbol, "1h", since_ms=since)
        s = df.close.resample("1D").last() if len(df) else pd.Series(dtype=float)
    else:
        df = store.candles("alpaca", symbol, "1d", since_ms=since)
        s = df.close
    s.index = pd.to_datetime(s.index).tz_convert("UTC").normalize() if len(s) else s.index
    _cache[key] = s.dropna()
    return _cache[key]


def correlation(store: Store, cfg, a, b, min_days=25):
    if a == b:
        return 1.0
    ra = _daily_closes(store, cfg, a).pct_change()
    rb = _daily_closes(store, cfg, b).pct_change()
    j = pd.concat([ra, rb], axis=1, join="inner").dropna()
    if len(j) < min_days:
        return None
    c = j.iloc[:, 0].corr(j.iloc[:, 1])
    return None if np.isnan(c) else float(c)


def correlated_open(store: Store, cfg, symbol, open_symbols):
    thr = cfg.get("correlation", {}).get("threshold", 0.7)
    out = []
    for o in open_symbols:
        c = correlation(store, cfg, symbol, o)
        if c is not None and c >= thr:
            out.append((o, c))
    return sorted(out, key=lambda x: -x[1])


def entry_block(store: Store, cfg, symbol, open_symbols):
    cc = cfg.get("correlation", {})
    if not cc.get("enabled", True):
        return None
    hits = correlated_open(store, cfg, symbol, open_symbols)
    if len(hits) >= cc.get("max_correlated", 2):
        names = ", ".join(f"{s.split('/')[0]} ({c:.2f})" for s, c in hits[:4])
        return f"🔗 already {len(hits)} open trades that move together with {symbol.split('/')[0]}: {names}"
    return None


def themes(store: Store, cfg, symbols):
    """Group open positions into 'bets' (assets that move together). Greedy clustering."""
    thr = cfg.get("correlation", {}).get("threshold", 0.7)
    left, groups = list(dict.fromkeys(symbols)), []
    while left:
        seed = left.pop(0)
        g = [seed]
        for s in left[:]:
            c = correlation(store, cfg, seed, s)
            if c is not None and c >= thr:
                g.append(s)
                left.remove(s)
        groups.append(g)
    return groups

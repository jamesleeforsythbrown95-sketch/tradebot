"""Builds the full data table a strategy sees for one coin: candles plus
  funding        - futures funding rate (crowd positioning)
  fng            - Crypto Fear & Greed index (0 = extreme fear, 100 = extreme greed)
  rs_72/168/336  - relative-strength rank of this coin among all followed coins (1 = strongest)
                   over the last 3 / 7 / 14 days
  btc_up         - 1 if BTC is above its 200-hour average (overall market in an uptrend)
Used identically by the Lab and the paper trader."""
import pandas as pd

from .indicators import sma
from .storage import Store, now_ms

LOOKBACKS = (72, 168, 336)
_cache = {}


def cross_section(store: Store, cfg, hours=None) -> pd.DataFrame:
    syms = [u["symbol"] for u in store.universe()] or list(cfg["symbols"])
    since = now_ms() - hours * 3_600_000 if hours else 0
    key = (tuple(syms), hours, store.last_candle_ts(cfg["exchange"], "BTC/USDT", "1h"))
    if key in _cache:
        return _cache[key]
    q = ("SELECT symbol, ts, close FROM candles WHERE exchange=? AND timeframe='1h' AND ts>=? AND symbol IN (%s)"
         % ",".join("?" * len(syms)))
    raw = store.query(q, (cfg["exchange"], since, *syms))
    wide = raw.pivot_table(index="ts", columns="symbol", values="close").sort_index()
    out = {}
    for lb in LOOKBACKS:
        r = (wide / wide.shift(lb) - 1).rank(axis=1, ascending=False, method="min")
        out[lb] = r
    btc = wide.get("BTC/USDT")
    btc_up = (btc > sma(btc, 200)).astype(float) if btc is not None else pd.Series(1.0, index=wide.index)
    _cache.clear()
    _cache[key] = (out, btc_up)
    return _cache[key]


def load(store: Store, cfg, symbol, tf="1h", limit=None) -> pd.DataFrame:
    df = store.candles_with_funding(cfg["exchange"], symbol, tf, limit=limit)
    if df.empty:
        return df
    # fear & greed (daily value carried forward)
    f = store.metric("MARKET", "fng")
    if len(f):
        m = pd.merge_asof(df[["ts"]].reset_index(drop=True), f.rename(columns={"value": "fng"}), on="ts", direction="backward")
        df["fng"] = m["fng"].to_numpy()
    else:
        df["fng"] = float("nan")
    # cross-coin relative strength (hourly timeframe only)
    if tf == "1h":
        hours = (limit + 400) if limit else None
        ranks, btc_up = cross_section(store, cfg, hours)
        for lb in LOOKBACKS:
            col = ranks[lb][symbol] if symbol in ranks[lb] else None
            df[f"rs_{lb}"] = col.reindex(df["ts"]).to_numpy() if col is not None else float("nan")
        df["btc_up"] = btc_up.reindex(df["ts"]).to_numpy()
    return df

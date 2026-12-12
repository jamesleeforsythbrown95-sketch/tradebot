"""Market condition ("regime") labels: bull, bear or sideways.

Crypto follows Bitcoin; stocks follow the S&P 500 (SPY), both on DAILY closes:
  bull     = above its 200-day average AND that average is rising (over 20 days)
  bear     = below its 200-day average AND that average is falling
  sideways = anything in between
Used to label every trade, and to show which strategies held up in past bear markets."""
import time

import pandas as pd

from .storage import Store

LABELS = ("bull", "bear", "sideways")
EMOJI = {"bull": "🐂", "bear": "🐻", "sideways": "↔️"}
_cache = {}


def regime_series(close: pd.Series, length=200, slope_days=20) -> pd.Series:
    """Daily closes (DatetimeIndex) -> label per day ('' while there isn't enough history)."""
    c = close.dropna()
    ma = c.rolling(length).mean()
    rising = ma > ma.shift(slope_days)
    lab = pd.Series("sideways", index=c.index)
    lab[(c > ma) & rising] = "bull"
    lab[(c < ma) & ~rising] = "bear"
    lab[ma.isna() | ma.shift(slope_days).isna()] = ""
    return lab


def _daily_close(store: Store, cfg, market: str) -> pd.Series:
    if market == "stocks":
        df = store.candles("alpaca", "SPY", "1d")
        s = df.close if len(df) else pd.Series(dtype=float)
    else:
        df = store.candles(cfg["exchange"], "BTC/USDT", "1h")
        s = df.close.resample("1D").last() if len(df) else pd.Series(dtype=float)
    if len(s):
        s.index = pd.to_datetime(s.index).tz_convert("UTC").normalize()
    return s


def market_regimes(store: Store, cfg, market: str) -> pd.Series:
    """Label for every day of history for a market (cached for 30 minutes)."""
    key = (store.path, market)
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < 1800:
        return hit[1]
    lab = regime_series(_daily_close(store, cfg, market))
    _cache[key] = (time.time(), lab)
    return lab


def label_at(labels: pd.Series, ts) -> str:
    """Label in force at a time (ms timestamp, Timestamp or string); '' if unknown."""
    if labels is None or labels.empty:
        return ""
    t = pd.Timestamp(ts, unit="ms", tz="UTC") if isinstance(ts, (int, float)) else pd.Timestamp(ts)
    if t.tzinfo is None:
        t = t.tz_localize("UTC")
    i = labels.index.searchsorted(t.normalize(), side="right") - 1
    return labels.iloc[i] if i >= 0 else ""


def current(store: Store, cfg, market: str) -> str:
    lab = market_regimes(store, cfg, market)
    lab = lab[lab != ""]
    return lab.iloc[-1] if len(lab) else ""


def by_regime(trades: list, labels: pd.Series) -> dict:
    """Group trades (dicts with entry_time, pnl_pct) by the market condition when they were entered."""
    out = {}
    for t in trades:
        r = label_at(labels, t["entry_time"]) or "unknown"
        out.setdefault(r, []).append(t["pnl_pct"])
    return {r: {"trades": len(v), "win_rate": round(sum(x > 0 for x in v) / len(v), 3),
                "avg": round(sum(v) / len(v), 5), "total": round(sum(v), 4)} for r, v in out.items()}

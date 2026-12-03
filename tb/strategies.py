"""Strategy library. Every strategy is a pure function:
    candles DataFrame + params  ->  Series of desired position (1 = long, 0 = flat)
computed using ONLY information up to and including each bar's close.
The backtester and the live paper trader both call make_target(), so what you test
is exactly what runs live.

Spot, long-only (no shorting/leverage). To add a strategy: write a function,
add it to REGISTRY and PARAM_GRID; the Lab tests it on every coin automatically.
"""
import numpy as np
import pandas as pd

from .indicators import efficiency_ratio, sma, zscore


def _hold(entries: pd.Series, exits: pd.Series) -> pd.Series:
    """Turn entry/exit triggers into a 1/0 position held between them."""
    state = pd.Series(np.nan, index=entries.index)
    state[exits.fillna(False).astype(bool)] = 0
    state[entries.fillna(False).astype(bool)] = 1
    return state.ffill().fillna(0).astype(int)


def breakout(df, lookback=48, vol_mult=1.5, exit_lookback=24):
    """Volume-confirmed breakout: close above the prior N-bar high on above-average volume."""
    hi = df["high"].shift(1).rolling(lookback).max()
    lo = df["low"].shift(1).rolling(exit_lookback).min()
    vol_ok = df["volume"] > vol_mult * df["volume"].shift(1).rolling(lookback).mean()
    return _hold((df["close"] > hi) & vol_ok, df["close"] < lo)


def ma_cross(df, fast=24, slow=120):
    """Trend following: long while the fast average is above the slow one."""
    return (sma(df["close"], fast) > sma(df["close"], slow)).astype(int)


def mean_reversion(df, lookback=48, entry_z=2.0, exit_z=0.0, trend_len=200):
    """Buy sharp dips inside an uptrend; exit when price returns to its average."""
    z = zscore(df["close"], lookback)
    uptrend = df["close"] > sma(df["close"], trend_len)
    return _hold((z < -entry_z) & uptrend, z > exit_z)


def funding_reversion(df, entry_funding=-0.0001, exit_funding=0.0001, trend_len=0):
    """Crowd positioning: when futures traders pay heavily to be SHORT (negative funding),
    the crowd is one-sided and squeezes are common -> go long; exit once funding normalises."""
    f = df.get("funding")
    if f is None or f.isna().all():
        return pd.Series(0, index=df.index)
    f3 = f.rolling(24, min_periods=1).mean()          # ~3 funding periods on 1h bars
    entries = f3 < entry_funding
    if trend_len:
        entries &= df["close"] > sma(df["close"], trend_len)
    return _hold(entries, f3 > exit_funding)


REGISTRY = {"breakout": breakout, "ma_cross": ma_cross, "mean_reversion": mean_reversion,
            "funding_reversion": funding_reversion}

# Search spaces (kept small on purpose: fewer combos = less luck-fitting).
# "regime" is a filter applied on top of any strategy (see make_target).
PARAM_GRID = {
    "breakout": {"lookback": [24, 48, 96], "vol_mult": [1.0, 1.5, 2.0], "exit_lookback": [12, 24, 48],
                 "regime": [None, "trending"]},
    "ma_cross": {"fast": [12, 24, 48], "slow": [96, 168, 336], "regime": [None, "trending"]},
    "mean_reversion": {"lookback": [24, 48, 96], "entry_z": [1.5, 2.0, 2.5], "trend_len": [100, 200]},
    "funding_reversion": {"entry_funding": [-0.0002, -0.0001, -0.00003], "exit_funding": [0.00005, 0.0002],
                          "trend_len": [0, 200]},
}

NICE_NAMES = {"breakout": "Breakout", "ma_cross": "Trend follow", "mean_reversion": "Dip buyer",
              "funding_reversion": "Crowd squeeze"}
DESCRIPTIONS = {
    "breakout": "Buys when price breaks above its recent high with strong volume.",
    "ma_cross": "Rides trends: holds while the short-term average is above the long-term one.",
    "mean_reversion": "Buys sharp dips in an uptrend and sells when price recovers.",
    "funding_reversion": "Buys when futures traders are crowded into bets on a fall (a squeeze often follows).",
}


def regime_filter(df, kind):
    """Market-condition filter. 'trending' = price moving cleanly (efficiency ratio > 0.3)
    AND above its 200-bar average. Keeps trend strategies out of choppy, falling markets."""
    if not kind:
        return pd.Series(True, index=df.index)
    if kind == "trending":
        return (efficiency_ratio(df["close"], 48) > 0.3) & (df["close"] > sma(df["close"], 200))
    raise ValueError(kind)


def make_target(name, df, params):
    p = dict(params or {})
    regime = p.pop("regime", None)
    t = REGISTRY[name](df, **p)
    if regime:
        ok = regime_filter(df, regime).fillna(False)
        entries = (t.diff() == 1) & ok                   # only ENTER in the right regime...
        t = _hold(entries, t == 0)                        # ...but exit on the strategy's own signal
    return t

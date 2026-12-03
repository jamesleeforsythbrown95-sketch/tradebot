"""Strategy library. Every strategy is a pure function:
    candles DataFrame + params  ->  Series of desired position (1 = long, 0 = flat)
computed using ONLY information up to and including each bar's close.
The backtester and the live paper trader both call the exact same functions,
so what you test is what runs live.

Spot, long-only for v1 (no shorting/leverage). New strategies: write a function,
add it to REGISTRY and PARAM_GRID - the research tools pick it up automatically.
"""
import numpy as np
import pandas as pd

from .indicators import efficiency_ratio, sma, zscore


def _hold(entries: pd.Series, exits: pd.Series) -> pd.Series:
    """Turn entry/exit triggers into a 1/0 position held between them."""
    state = pd.Series(np.nan, index=entries.index)
    state[exits.fillna(False)] = 0
    state[entries.fillna(False)] = 1
    return state.ffill().fillna(0).astype(int)


def breakout(df, lookback=48, vol_mult=1.5, exit_lookback=24, regime_len=48, min_er=0.0):
    """Volume-confirmed breakout: close above the prior N-bar high on above-average volume."""
    hi = df["high"].shift(1).rolling(lookback).max()
    lo = df["low"].shift(1).rolling(exit_lookback).min()
    vol_ok = df["volume"] > vol_mult * df["volume"].shift(1).rolling(lookback).mean()
    entries = (df["close"] > hi) & vol_ok
    if min_er > 0:
        entries &= efficiency_ratio(df["close"], regime_len) > min_er
    return _hold(entries, df["close"] < lo)


def ma_cross(df, fast=24, slow=120):
    """Simple trend following: long while the fast average is above the slow one."""
    return (sma(df["close"], fast) > sma(df["close"], slow)).astype(int)


def mean_reversion(df, lookback=48, entry_z=2.0, exit_z=0.0, trend_len=200):
    """Buy sharp dips inside an uptrend, exit when price returns to its average."""
    z = zscore(df["close"], lookback)
    uptrend = df["close"] > sma(df["close"], trend_len)
    return _hold((z < -entry_z) & uptrend, z > exit_z)


REGISTRY = {"breakout": breakout, "ma_cross": ma_cross, "mean_reversion": mean_reversion}

# Search spaces for the Strategy Lab (kept deliberately small: fewer combos = less overfitting)
PARAM_GRID = {
    "breakout": {"lookback": [24, 48, 96], "vol_mult": [1.0, 1.5, 2.0], "exit_lookback": [12, 24, 48]},
    "ma_cross": {"fast": [12, 24, 48], "slow": [96, 168, 336]},
    "mean_reversion": {"lookback": [24, 48, 96], "entry_z": [1.5, 2.0, 2.5], "trend_len": [100, 200]},
}

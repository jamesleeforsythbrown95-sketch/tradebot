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

from .indicators import efficiency_ratio, rsi, sma, zscore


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


def fear_bounce(df, max_fng=20, exit_fng=50, confirm=24):
    """Your thesis, made testable: when the whole market is in extreme fear (Fear & Greed at or
    below max_fng), wait for this coin to show a first sign of recovery (closes above its
    `confirm`-hour average), then buy. Exit when fear has faded (index above exit_fng) or price
    breaks to a new 2-day low."""
    f = df.get("fng")
    if f is None or f.isna().all():
        return pd.Series(0, index=df.index)
    fearful = f.rolling(72, min_periods=1).min() <= max_fng          # extreme fear in the last 3 days
    turning = (df["close"] > sma(df["close"], confirm)) & (df["close"].shift(1) <= sma(df["close"], confirm).shift(1))
    exits = (f > exit_fng) | (df["close"] < df["low"].shift(1).rolling(48).min())
    return _hold(fearful & turning, exits)


def rsi_dip(df, rsi_len=2, entry=10, exit_len=5, trend_len=200):
    """Classic stock dip-buy (Larry Connors style): in a long-term uptrend (above the 200-day
    average), buy when the very short-term RSI is deeply oversold; sell when price closes back
    above its short `exit_len`-day average. Built for daily stock/ETF data."""
    r = rsi(df["close"], rsi_len)
    entries = (r < entry) & (df["close"] > sma(df["close"], trend_len))
    return _hold(entries, df["close"] > sma(df["close"], exit_len))


def rotation(df, lookback=168, top_k=5, trend_len=200):
    """Momentum rotation: own the strongest coins. Long while this coin ranks in the top `top_k`
    of all followed coins by `lookback`-hour return, is above its own trend, and BTC is in an
    uptrend. Exit when it drops out of the top 2x`top_k` or BTC turns down (-> cash)."""
    rank, btc_up = df.get(f"rs_{lookback}"), df.get("mkt_up", df.get("btc_up"))
    if rank is None or rank.isna().all():
        return pd.Series(0, index=df.index)
    btc_ok = btc_up.fillna(0) > 0 if btc_up is not None else True
    entries = (rank <= top_k) & (df["close"] > sma(df["close"], trend_len)) & btc_ok
    exits = (rank > 2 * top_k) | ~btc_ok
    return _hold(entries, exits)


def safe_haven(df, lookback=63, top_k=10, trend_len=50):
    """Bear-market shelter (stocks): only while the S&P 500 is BELOW its 200-day average, hold this
    asset if it is among the `top_k` strongest of all followed stocks over `lookback` days and above its
    own trend. Naturally picks gold, bonds, defensive sectors and inverse ETFs in a downturn.
    Exit when the market recovers, it drops out of the top 2x`top_k`, or its own trend breaks."""
    rank, up = df.get(f"rs_{lookback}"), df.get("mkt_up")
    if rank is None or up is None or rank.isna().all():
        return pd.Series(0, index=df.index)
    bear = up.fillna(1) == 0
    above = df["close"] > sma(df["close"], trend_len)
    entries = bear & (rank <= top_k) & above
    exits = ~bear | (rank > 2 * top_k) | ~above
    return _hold(entries, exits)


def _hold_max(entries, exits, max_bars):
    """Like _hold, but also exits after max_bars (a time stop)."""
    e, x = entries.fillna(False).to_numpy(), exits.fillna(False).to_numpy()
    out, pos, held = np.zeros(len(e), dtype=int), 0, 0
    for i in range(len(e)):
        if pos:
            held += 1
            if x[i] or held >= max_bars:
                pos = 0
        elif e[i]:
            pos, held = 1, 0
        out[i] = pos
    return pd.Series(out, index=entries.index)


def fear_fading(df, low=15, trigger=25, exit_fng=55):
    """Your thesis, improved: don't buy the first bounce in a panic. Wait until the Fear & Greed
    index has hit an extreme low (<= low) in the last 2 weeks AND then climbs back above `trigger`
    (fear is fading), with price above its 2-day average. Exit when greed returns (>= exit_fng)
    or price makes a new 1-week low."""
    f = df.get("fng")
    if f is None or f.isna().all():
        return pd.Series(0, index=df.index)
    was_extreme = f.rolling(24 * 14, min_periods=1).min() <= low
    crossed = (f > trigger) & (f.shift(1) <= trigger)
    recent_cross = crossed.rolling(24, min_periods=1).max().astype(bool)        # within the last day
    entries = was_extreme & recent_cross & (df["close"] > sma(df["close"], 48))
    exits = (f >= exit_fng) | (df["close"] < df["low"].shift(1).rolling(168).min())
    return _hold(entries, exits)


def crash_rebound(df, drop=0.15, bounce=0.05, hold=120):
    """After a crash (price fell `drop` or more from its 2-day high), buy once it has bounced
    `bounce` off the low AND broken above its last 6-hour high. Exit after `hold` hours, or if
    price falls back below the crash low."""
    hi48 = df["high"].rolling(48).max()
    low24 = df["low"].rolling(24).min()
    crashed = (low24 / hi48.shift(24) - 1) <= -drop
    entries = crashed & (df["close"] >= low24 * (1 + bounce)) & (df["close"] > df["high"].shift(1).rolling(6).max())
    exits = df["close"] < low24.shift(1)
    return _hold_max(entries, exits, hold)


REGISTRY = {"breakout": breakout, "ma_cross": ma_cross, "mean_reversion": mean_reversion,
            "funding_reversion": funding_reversion, "fear_bounce": fear_bounce, "rotation": rotation,
            "fear_fading": fear_fading, "crash_rebound": crash_rebound, "rsi_dip": rsi_dip,
            "safe_haven": safe_haven}

# Search spaces (kept small on purpose: fewer combos = less luck-fitting).
# "regime" is a filter applied on top of any strategy (see make_target).
PARAM_GRID = {
    "breakout": {"lookback": [24, 48, 96], "vol_mult": [1.0, 1.5, 2.0], "exit_lookback": [12, 24, 48],
                 "regime": [None, "trending"]},
    "ma_cross": {"fast": [12, 24, 48], "slow": [96, 168, 336], "regime": [None, "trending"]},
    "mean_reversion": {"lookback": [24, 48, 96], "entry_z": [1.5, 2.0, 2.5], "trend_len": [100, 200]},
    "funding_reversion": {"entry_funding": [-0.0002, -0.0001, -0.00003], "exit_funding": [0.00005, 0.0002],
                          "trend_len": [0, 200]},
    "fear_bounce": {"max_fng": [15, 20, 25], "exit_fng": [40, 55], "confirm": [12, 24, 48]},
    "rotation": {"lookback": [72, 168, 336], "top_k": [3, 5]},
    "fear_fading": {"low": [10, 15, 20], "trigger": [20, 25, 30], "exit_fng": [45, 60]},
    "crash_rebound": {"drop": [0.10, 0.15, 0.20], "bounce": [0.03, 0.06], "hold": [72, 168]},
}

# Stock search spaces (DAILY bars: numbers are trading days)
STOCK_PARAM_GRID = {
    "ma_cross": {"fast": [20, 50], "slow": [100, 200], "regime": [None, "trending"]},
    "breakout": {"lookback": [20, 55, 100], "vol_mult": [1.0, 1.5], "exit_lookback": [10, 20]},
    "mean_reversion": {"lookback": [5, 10, 20], "entry_z": [1.5, 2.0, 2.5], "trend_len": [200]},
    "rsi_dip": {"rsi_len": [2, 3], "entry": [5, 10, 15], "exit_len": [5, 10]},
    "rotation": {"lookback": [63, 126, 252], "top_k": [5, 10]},
    "safe_haven": {"lookback": [63, 126], "top_k": [5, 10, 20], "trend_len": [20, 50]},
}

# Hourly STOCK bars (~7 per trading day, regular hours): lookbacks in hours. 35 h ~ 1 week, 140 h ~ 1 month.
STOCK_HOURLY_GRID = {
    "breakout": {"lookback": [35, 70, 140], "vol_mult": [1.0, 1.5], "exit_lookback": [14, 35]},
    "ma_cross": {"fast": [35, 70], "slow": [140, 350], "regime": [None, "trending"]},
    "mean_reversion": {"lookback": [14, 35], "entry_z": [1.5, 2.0, 2.5], "trend_len": [350]},
    "rsi_dip": {"rsi_len": [2, 3], "entry": [5, 10, 15], "exit_len": [7, 14]},
}

NICE_NAMES = {"breakout": "Breakout", "ma_cross": "Trend follow", "mean_reversion": "Dip buyer",
              "funding_reversion": "Crowd squeeze", "fear_bounce": "Fear bounce", "rotation": "Momentum rotation",
              "fear_fading": "Fear fading", "crash_rebound": "Crash rebound", "rsi_dip": "RSI dip",
              "safe_haven": "Safe haven"}
DESCRIPTIONS = {
    "safe_haven": "Bear-market shelter: when the S&P 500 is in a downtrend, holds the strongest safe assets "
                  "(gold, bonds, defensive sectors, inverse ETFs) and steps out when the market recovers.",
    "breakout": "Buys when price breaks above its recent high with strong volume.",
    "ma_cross": "Rides trends: holds while the short-term average is above the long-term one.",
    "mean_reversion": "Buys sharp dips in an uptrend and sells when price recovers.",
    "funding_reversion": "Buys when futures traders are crowded into bets on a fall (a squeeze often follows).",
    "fear_bounce": "Buys the first recovery after the whole market hits extreme fear; sells when fear fades.",
    "rotation": "Holds only the strongest coins of the 30 while the market is rising; cash otherwise.",
    "fear_fading": "Waits for extreme fear to start fading (index climbing back up), then buys; sells when greed returns.",
    "crash_rebound": "After a 15%+ crash, buys the first strong recovery and holds for a few days with a tight stop.",
    "rsi_dip": "Stocks: buys a sharp short-term dip while the long-term trend is up; sells on the first recovery.",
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
    if name.startswith("recipe_"):                       # 🔬 research-bot recipe: data, not code
        from .recipes import recipe_target
        return recipe_target(df, p["recipe"])
    regime = p.pop("regime", None)
    p.pop("profit_exits", None)                          # profit-taking options, not strategy parameters
    p.pop("profit_mode", None)
    t = REGISTRY[name](df, **p)
    if regime:
        ok = regime_filter(df, regime).fillna(False)
        entries = (t.diff() == 1) & ok                   # only ENTER in the right regime...
        t = _hold(entries, t == 0)                        # ...but exit on the strategy's own signal
    return t

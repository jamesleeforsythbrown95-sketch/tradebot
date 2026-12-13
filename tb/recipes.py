"""🔬 Strategy RECIPES: strategies described as data, built only from approved building blocks.

The research bot (Claude) proposes recipes as JSON. Nothing it writes is ever run as code: a recipe is
validated against the blocks below, then evaluated by this file. The Lab tests recipes exactly like
built-in strategies; only passes reach paper trading.

Recipe = {"id", "name", "idea", "market": crypto|stocks|stocks_1h,
          "entry": [condition, ...]   (ALL must be true to buy),
          "exit":  [condition, ...]   (ANY true sells),
          "max_hold_bars": int or null}
Condition = {"block": <name>, "len": int (if the block takes one), "op": "<" | ">", "value": number}
"""
import json
import os
import re

import numpy as np
import pandas as pd

from .indicators import atr, rsi, sma, zscore

LEN_RANGE = (2, 400)
# block -> (needs len?, description, value range, markets it works on)
BLOCKS = {
    "rsi":           (True,  "RSI over len bars (0-100)", (0, 100), "all"),
    "zscore":        (True,  "price's distance from its len-bar average, in standard deviations", (-6, 6), "all"),
    "pct_from_sma":  (True,  "price vs its len-bar average, as a fraction (0.05 = 5% above)", (-1, 1), "all"),
    "ret":           (True,  "return over the last len bars, as a fraction", (-1, 2), "all"),
    "new_high":      (True,  "1 if price closed above the highest high of the previous len bars, else 0", (0, 1), "all"),
    "new_low":       (True,  "1 if price closed below the lowest low of the previous len bars, else 0", (0, 1), "all"),
    "vol_ratio":     (True,  "volume vs its len-bar average (2 = double)", (0, 20), "all"),
    "atr_pct":       (True,  "average true range over len bars as a fraction of price (volatility)", (0, 1), "all"),
    "market_up":     (False, "1 if the overall market (BTC for crypto, S&P 500 for stocks) is above its long average", (0, 1), "all"),
    "fear_greed":    (False, "crypto Fear & Greed index (0 extreme fear - 100 extreme greed)", (0, 100), "crypto"),
    "funding":       (False, "perpetual funding rate (negative = crowd short), e.g. -0.0002", (-0.01, 0.01), "crypto"),
    "rank_63":       (False, "strength rank vs all followed stocks over 63 days (1 = strongest)", (1, 200), "stocks"),
    "rank_126":      (False, "strength rank over 126 days (1 = strongest)", (1, 200), "stocks"),
}
MARKETS = ("crypto", "stocks", "stocks_1h")


class RecipeError(ValueError):
    pass


def validate(rec: dict) -> dict:
    """Return a cleaned recipe or raise RecipeError. Strict: unknown keys/blocks are rejected."""
    if not isinstance(rec, dict):
        raise RecipeError("recipe must be an object")
    rid = re.sub(r"[^a-z0-9_]", "", str(rec.get("id", "")).lower())[:24]
    if not rid:
        raise RecipeError("missing id")
    market = rec.get("market")
    if market not in MARKETS:
        raise RecipeError(f"market must be one of {MARKETS}")
    out = {"id": rid, "name": str(rec.get("name", rid))[:40], "idea": str(rec.get("idea", ""))[:300],
           "market": market, "entry": [], "exit": [],
           "max_hold_bars": rec.get("max_hold_bars")}
    mh = out["max_hold_bars"]
    if mh is not None and (not isinstance(mh, int) or not 1 <= mh <= 2000):
        raise RecipeError("max_hold_bars must be an integer 1-2000 or null")
    for part, lo, hi in (("entry", 1, 4), ("exit", 0, 4)):
        conds = rec.get(part) or []
        if not isinstance(conds, list) or not lo <= len(conds) <= hi:
            raise RecipeError(f"{part}: {lo}-{hi} conditions")
        for c in conds:
            b = c.get("block") if isinstance(c, dict) else None
            if b not in BLOCKS:
                raise RecipeError(f"unknown block {b!r}")
            needs_len, _, (vlo, vhi), mk = BLOCKS[b]
            if mk != "all" and not market.startswith(mk):
                raise RecipeError(f"block {b} doesn't work on {market}")
            op, val = c.get("op"), c.get("value")
            if op not in ("<", ">") or not isinstance(val, (int, float)) or not vlo <= val <= vhi:
                raise RecipeError(f"{b}: op must be < or >, value within {vlo}..{vhi}")
            cc = {"block": b, "op": op, "value": float(val)}
            if needs_len:
                n = c.get("len")
                if not isinstance(n, int) or not LEN_RANGE[0] <= n <= LEN_RANGE[1]:
                    raise RecipeError(f"{b}: len must be an integer {LEN_RANGE}")
                cc["len"] = n
            out[part].append(cc)
    if not out["exit"] and out["max_hold_bars"] is None:
        raise RecipeError("needs at least one exit condition or max_hold_bars")
    return out


def _series(df: pd.DataFrame, c: dict) -> pd.Series:
    b, n, close = c["block"], c.get("len"), df["close"]
    if b == "rsi":
        return rsi(close, n)
    if b == "zscore":
        return zscore(close, n)
    if b == "pct_from_sma":
        return close / sma(close, n) - 1
    if b == "ret":
        return close / close.shift(n) - 1
    if b == "new_high":
        return (close > df["high"].rolling(n).max().shift(1)).astype(float)
    if b == "new_low":
        return (close < df["low"].rolling(n).min().shift(1)).astype(float)
    if b == "vol_ratio":
        return df["volume"] / sma(df["volume"], n)
    if b == "atr_pct":
        return atr(df, n) / close
    if b == "market_up":
        col = "mkt_up" if "mkt_up" in df else "btc_up" if "btc_up" in df else None
        return df[col].astype(float) if col else pd.Series(np.nan, index=df.index)
    if b == "fear_greed":
        return df["fng"] if "fng" in df else pd.Series(np.nan, index=df.index)
    if b == "funding":
        return df["funding"] if "funding" in df else pd.Series(np.nan, index=df.index)
    if b in ("rank_63", "rank_126"):
        col = "rs_" + b.split("_")[1]
        return df[col] if col in df else pd.Series(np.nan, index=df.index)
    raise RecipeError(b)


def _cond(df, c) -> pd.Series:
    s = _series(df, c)
    return (s < c["value"]) if c["op"] == "<" else (s > c["value"])    # NaN compares False: no trade


def recipe_target(df: pd.DataFrame, recipe: dict) -> pd.Series:
    """Target position (0/1) for a validated recipe. Only past and current bars are used."""
    entry = pd.Series(True, index=df.index)
    for c in recipe["entry"]:
        entry &= _cond(df, c)
    exits = pd.Series(False, index=df.index)
    for c in recipe["exit"]:
        exits |= _cond(df, c)
    pos, held, out = 0, 0, np.zeros(len(df), dtype=int)
    e, x, mh = entry.to_numpy(), exits.to_numpy(), recipe.get("max_hold_bars")
    for i in range(len(df)):
        if pos:
            held += 1
            if x[i] or (mh and held >= mh):
                pos, held = 0, 0
        elif e[i]:
            pos, held = 1, 0
        out[i] = pos
    return pd.Series(out, index=df.index)


# ---------------------------------------------------------------- recipe book (reports/recipes.json)

def book_path(cfg):
    return os.path.join(cfg["reports_dir"], "recipes.json")


def load_book(cfg) -> list[dict]:
    try:
        return json.load(open(book_path(cfg))).get("recipes", [])
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def save_book(cfg, recipes):
    p = book_path(cfg)
    with open(p + ".tmp", "w") as f:
        json.dump({"recipes": recipes}, f, indent=1)
    os.replace(p + ".tmp", p)


def active(cfg, market: str) -> list[dict]:
    return [r for r in load_book(cfg) if r.get("status", "active") == "active" and r["market"] == market]


def strategy_key(recipe) -> str:
    return f"recipe_{recipe['id']}"

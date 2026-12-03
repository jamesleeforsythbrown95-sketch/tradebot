"""Backtester + Strategy Lab.

Honesty rules built in:
  * Signals use bar t's close; orders fill at bar t+1's OPEN (no look-ahead).
  * Fees + slippage on every fill; protective stops checked against each bar's low.
  * Same risk manager as live.
  * Walk-forward: parameters chosen on a past window, scored only on the NEXT window.
  * Holdout: the final slice of history is locked away and touched once, at the end.
"""
import itertools
import json
import math
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from . import risk as R
from .config import TF_MS
from .indicators import atr
from .strategies import PARAM_GRID, REGISTRY


# ---------------------------------------------------------------------------
# Core simulator
# ---------------------------------------------------------------------------
def simulate(df: pd.DataFrame, target: pd.Series, cfg: dict, start=0, end=None, cash0=10_000.0):
    """Simulate trading `target` positions over df.iloc[start:end]."""
    risk, costs = cfg["risk"], cfg["costs"]
    fee = costs["fee_rate"]
    o, h, l, c = (df[k].to_numpy() for k in ("open", "high", "low", "close"))
    a = atr(df).to_numpy()
    tgt = target.to_numpy()
    days = df.index.floor("D")
    end = len(df) if end is None else end

    cash, qty, stop, entry = cash0, 0.0, 0.0, 0.0
    peak, day, day_start, halted = cash0, None, cash0, False
    eq, trades = np.empty(end - start), []
    entry_time = None

    def close_pos(i, px, reason):
        nonlocal cash, qty
        fill = R.sell_fill(px, costs)
        proceeds = qty * fill
        cash += proceeds - proceeds * fee
        trades.append({"entry_time": str(entry_time), "exit_time": str(df.index[i]), "entry": entry,
                       "exit": fill, "pnl_pct": (fill * (1 - fee)) / (entry * (1 + fee)) - 1, "reason": reason})
        qty = 0.0

    for k, i in enumerate(range(start, end)):
        if days[i] != day:
            day, day_start = days[i], cash + qty * o[i]
        if i > start and not halted:
            # 1) act on yesterday-close's signal at today's open
            if qty > 0 and tgt[i - 1] == 0:
                close_pos(i, o[i], "signal")
            elif qty == 0 and tgt[i - 1] == 1:
                equity_now = cash
                if not R.daily_loss_breached(equity_now, day_start, risk):
                    fill = R.buy_fill(o[i], costs)
                    q, st = R.position_size(equity_now, fill, a[i - 1], risk)
                    if q > 0:
                        cost = q * fill * (1 + fee)
                        if cost > cash:
                            q = cash / (fill * (1 + fee))
                            cost = cash
                        cash -= cost
                        qty, stop, entry, entry_time = q, st, fill, df.index[i]
            # 2) protective stop inside the bar
            if qty > 0 and l[i] <= stop:
                close_pos(i, min(o[i], stop), "stop")
        equity = cash + qty * c[i]
        peak = max(peak, equity)
        if not halted and R.drawdown_breached(equity, peak, risk):
            if qty > 0:
                close_pos(i, c[i], "max_drawdown_halt")
            equity, halted = cash, True
        eq[k] = equity

    if qty > 0:
        close_pos(end - 1, c[end - 1], "end_of_test")
        eq[-1] = cash
    return pd.Series(eq, index=df.index[start:end]), trades, halted


def metrics(equity: pd.Series, trades: list, tf: str, bh: pd.Series | None = None) -> dict:
    rets = equity.pct_change().dropna()
    per_year = 365 * 86_400_000 / TF_MS[tf]
    years = max(len(equity) / per_year, 1e-9)
    total = equity.iloc[-1] / equity.iloc[0] - 1
    dd = (equity / equity.cummax() - 1).min()
    sharpe = rets.mean() / rets.std() * math.sqrt(per_year) if rets.std() > 0 else 0.0
    wins = [t for t in trades if t["pnl_pct"] > 0]
    gross_win = sum(t["pnl_pct"] for t in wins)
    gross_loss = -sum(t["pnl_pct"] for t in trades if t["pnl_pct"] <= 0)
    m = {"total_return": total, "cagr": (1 + total) ** (1 / years) - 1 if total > -1 else -1,
         "max_drawdown": dd, "sharpe": sharpe, "trades": len(trades),
         "win_rate": len(wins) / len(trades) if trades else 0.0,
         "profit_factor": gross_win / gross_loss if gross_loss > 0 else (float("inf") if gross_win else 0.0)}
    if bh is not None:
        m["buy_hold_return"] = bh.iloc[-1] / bh.iloc[0] - 1
        m["beats_buy_hold"] = total > m["buy_hold_return"]
    return {k: (round(v, 4) if isinstance(v, float) and math.isfinite(v) else v) for k, v in m.items()}


# ---------------------------------------------------------------------------
# Strategy Lab: walk-forward search + holdout check
# ---------------------------------------------------------------------------
def _combos(grid):
    keys = list(grid)
    return [dict(zip(keys, v)) for v in itertools.product(*grid.values())]


def walk_forward(df, strategy, cfg, tf="1h", train_bars=24 * 365, test_bars=24 * 90,
                 holdout_frac=0.2, min_trades=8, grid=None):
    fn = REGISTRY[strategy]
    combos = _combos(grid or PARAM_GRID[strategy])
    targets = {json.dumps(p, sort_keys=True): fn(df, **p) for p in combos}   # causal -> safe to precompute

    n = len(df)
    holdout_start = int(n * (1 - holdout_frac))
    windows, oos_parts, oos_trades, chosen = [], [], [], []
    s = 0
    while s + train_bars + test_bars <= holdout_start:
        tr0, tr1, te1 = s, s + train_bars, s + train_bars + test_bars
        best, best_score = None, -np.inf
        for key, t in targets.items():
            eq, tr, _ = simulate(df, t, cfg, tr0, tr1)
            m = metrics(eq, tr, tf)
            score = m["sharpe"] if m["trades"] >= min_trades else -np.inf
            if score > best_score:
                best, best_score = key, score
        if best is None:
            best = next(iter(targets))
        eq, tr, _ = simulate(df, targets[best], cfg, tr1, te1)
        m = metrics(eq, tr, tf)
        windows.append({"train_start": str(df.index[tr0]), "test_start": str(df.index[tr1]),
                        "test_end": str(df.index[te1 - 1]), "params": json.loads(best),
                        "train_sharpe": round(best_score, 3) if math.isfinite(best_score) else None,
                        "test_return": m["total_return"], "test_sharpe": m["sharpe"], "test_trades": m["trades"]})
        oos_parts.append(eq.pct_change().fillna(0))
        oos_trades += tr
        chosen.append(best)
        s += test_bars

    if not windows:
        raise ValueError(f"Not enough data for walk-forward: {n} bars")

    oos_ret = pd.concat(oos_parts)
    oos_eq = 10_000 * (1 + oos_ret).cumprod()
    bh = df["close"].loc[oos_eq.index]
    oos = metrics(oos_eq, oos_trades, tf, bh)
    oos["pct_windows_profitable"] = round(np.mean([w["test_return"] > 0 for w in windows]), 3)
    oos["param_stability"] = round(max(chosen.count(k) for k in set(chosen)) / len(chosen), 3)

    # Holdout: most recently selected params, evaluated ONCE on never-seen data
    final_params = chosen[-1]
    h_eq, h_tr, h_halt = simulate(df, targets[final_params], cfg, holdout_start, n)
    hold = metrics(h_eq, h_tr, tf, df["close"].iloc[holdout_start:])
    hold["halted"] = h_halt

    verdict = grade(oos, hold)
    return {"strategy": strategy, "timeframe": tf, "bars": n, "combos_tested": len(combos),
            "windows": windows, "out_of_sample": oos, "holdout": hold,
            "recommended_params": json.loads(final_params), "verdict": verdict,
            "oos_equity": {str(k.date()): v for k, v in oos_eq.resample("1D").last().dropna().round(2).items()},
            "holdout_trades": h_tr[-50:]}


def grade(oos: dict, hold: dict) -> dict:
    """Selector gates. A strategy must pass ALL to be promoted to paper trading."""
    checks = {
        "oos_sharpe_above_0.5": oos["sharpe"] > 0.5,
        "oos_profit_factor_above_1.2": (oos["profit_factor"] or 0) > 1.2,
        "oos_drawdown_under_25pct": oos["max_drawdown"] > -0.25,
        "majority_windows_profitable": oos["pct_windows_profitable"] >= 0.5,
        "enough_trades": oos["trades"] >= 30,
        "holdout_positive": hold["total_return"] > 0,
        "holdout_not_halted": not hold["halted"],
    }
    return {"promote_to_paper": all(checks.values()), "checks": checks}


def run_lab(store, cfg, symbols=None, strategies=None, tf="1h"):
    results = []
    for sym in symbols or cfg["symbols"]:
        df = store.candles(cfg["exchange"], sym, tf)
        if len(df) < 24 * 500:
            print(f"[lab] {sym}: only {len(df)} bars - run backfill first"); continue
        for strat in strategies or list(REGISTRY):
            print(f"[lab] {sym} {strat} ...", flush=True)
            r = walk_forward(df, strat, cfg, tf)
            r["symbol"] = sym
            results.append(r)
            v = r["verdict"]["promote_to_paper"]
            o = r["out_of_sample"]
            print(f"      OOS return {o['total_return']:+.1%}  sharpe {o['sharpe']:.2f}  maxDD {o['max_drawdown']:.1%}"
                  f"  vs buy&hold {o['buy_hold_return']:+.1%}  -> {'PROMOTE' if v else 'reject'}")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    path = f"{cfg['reports_dir']}/lab_{stamp}.json"
    with open(path, "w") as f:
        json.dump({"created": stamp, "config_costs": cfg["costs"], "config_risk": cfg["risk"],
                   "results": results}, f, indent=1, default=str)
    store.event("info", "lab", f"Lab run complete: {len(results)} tests -> {path}")
    return path, results

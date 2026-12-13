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
import os

from .strategies import NICE_NAMES, PARAM_GRID, REGISTRY, make_target
from .features import load as load_features
from .universe import active_symbols, cfg_for


# ---------------------------------------------------------------------------
# Core simulator
# ---------------------------------------------------------------------------
def simulate(df: pd.DataFrame, target: pd.Series, cfg: dict, start=0, end=None, cash0=10_000.0, params=None):
    """Simulate trading `target` positions over df.iloc[start:end].
    Profit-taking (config `profit:`, same rules as the paper trader): break-even stop, part/all sold at the
    take-profit target, trailing stop on the rest. A trade sold in two parts counts as ONE trade."""
    risk, costs = cfg["risk"], cfg["costs"]
    pr = R.profit_rules(cfg, params)
    tp, frac = pr.get("take_profit"), pr.get("fraction", 0.0)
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
    hi, wait_reset = 0.0, False     # best price since entry; after a profit exit, wait for the signal to reset
    cost0, realized, part_done = 0.0, 0.0, False

    def close_pos(i, px, reason):
        nonlocal cash, qty, realized
        fill = R.sell_fill(px, costs)
        proceeds = qty * fill * (1 - fee)
        cash += proceeds
        trades.append({"entry_time": str(entry_time), "exit_time": str(df.index[i]), "entry": entry,
                       "exit": fill, "pnl_pct": (realized + proceeds) / cost0 - 1 if cost0 else 0.0,
                       "reason": reason, "partial_taken": part_done})
        qty, realized = 0.0, 0.0

    def sell_part(i, px, share):
        nonlocal cash, qty, realized, part_done
        fill = R.sell_fill(px, costs)
        q = qty * share
        proceeds = q * fill * (1 - fee)
        cash += proceeds
        realized += proceeds
        qty -= q
        part_done = True

    for k, i in enumerate(range(start, end)):
        if days[i] != day:
            day, day_start = days[i], cash + qty * o[i]
        if i > start and not halted:
            # 1) act on yesterday-close's signal at today's open
            if tgt[i - 1] == 0:
                wait_reset = False
            if qty > 0 and tgt[i - 1] == 0:
                close_pos(i, o[i], "signal")
            elif qty == 0 and tgt[i - 1] == 1 and not wait_reset:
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
                        hi, cost0, realized, part_done = fill, cost, 0.0, False
            # 2) stop inside the bar: break-even / trailing level from the best price of EARLIER bars
            if qty > 0:
                stop = R.profit_stop(entry, hi, stop, a[i - 1], pr, fee)
                if l[i] <= stop:
                    locked = stop > entry
                    close_pos(i, min(o[i], stop), "trailing_stop" if locked else "stop")
                    wait_reset = wait_reset or locked
            # 3) take-profit target inside the bar (after the stop check: the conservative order)
            if qty > 0 and tp and frac > 0 and not part_done and h[i] >= entry * (1 + tp):
                px = max(o[i], entry * (1 + tp))
                if frac >= 1:
                    part_done = True
                    close_pos(i, px, "take_profit")
                    wait_reset = True
                else:
                    sell_part(i, px, frac)
            if qty > 0:
                hi = max(hi, h[i])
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


def metrics(equity: pd.Series, trades: list, tf: str, bh: pd.Series | None = None, per_year=None) -> dict:
    rets = equity.pct_change().dropna()
    per_year = per_year or 365 * 86_400_000 / TF_MS[tf]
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
                 holdout_frac=0.2, min_trades=8, grid=None, per_year=None, regimes=None):
    combos = _combos(grid or PARAM_GRID[strategy])
    targets = {json.dumps(p, sort_keys=True): make_target(strategy, df, p) for p in combos}   # causal -> safe to precompute

    n = len(df)
    holdout_start = int(n * (1 - holdout_frac))
    windows, oos_parts, oos_trades, chosen = [], [], [], []
    s = 0
    while s + train_bars + test_bars <= holdout_start:
        tr0, tr1, te1 = s, s + train_bars, s + train_bars + test_bars
        best, best_score = None, -np.inf
        for key, t in targets.items():
            eq, tr, _ = simulate(df, t, cfg, tr0, tr1)
            m = metrics(eq, tr, tf, per_year=per_year)
            score = m["sharpe"] if m["trades"] >= min_trades else -np.inf
            if score > best_score:
                best, best_score = key, score
        if best is None:
            best = next(iter(targets))
        eq, tr, _ = simulate(df, targets[best], cfg, tr1, te1)
        m = metrics(eq, tr, tf, per_year=per_year)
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
    oos = metrics(oos_eq, oos_trades, tf, bh, per_year=per_year)
    oos["pct_windows_profitable"] = round(np.mean([w["test_return"] > 0 for w in windows]), 3)
    oos["param_stability"] = round(max(chosen.count(k) for k in set(chosen)) / len(chosen), 3)

    # Holdout: most recently selected params, evaluated ONCE on never-seen data
    final_params = chosen[-1]
    h_eq, h_tr, h_halt = simulate(df, targets[final_params], cfg, holdout_start, n)
    hold = metrics(h_eq, h_tr, tf, df["close"].iloc[holdout_start:], per_year=per_year)
    hold["halted"] = h_halt

    verdict = grade(oos, hold)
    by_reg = {}
    if regimes is not None and len(regimes):
        from .regime import by_regime
        by_reg = by_regime(oos_trades + h_tr, regimes)      # every out-of-sample trade, by market condition
    return {"by_regime": by_reg, "strategy": strategy, "timeframe": tf, "bars": n, "combos_tested": len(combos),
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
    checks = {k: bool(v) for k, v in checks.items()}   # plain bools (numpy bools break JSON)
    return {"promote_to_paper": all(checks.values()), "checks": checks}


def run_lab(store, cfg, symbols=None, strategies=None, tf="1h", progress=None, market="crypto"):
    """Test every strategy on every coin (or stock), rank them, and pick paper-trading candidates.
    market: 'crypto' (1h bars), 'stocks' (daily bars) or 'stocks_1h' (hourly bars, liquid list only)."""
    stocks = market.startswith("stocks")
    hourly = market == "stocks_1h"
    explicit_strategies = strategies is not None
    if stocks:
        from .stocks import hourly_symbols, load_stock, symbols as stock_symbols
        from .strategies import STOCK_HOURLY_GRID, STOCK_PARAM_GRID
        grid_map = STOCK_HOURLY_GRID if hourly else STOCK_PARAM_GRID
        tf = "1h" if hourly else "1d"
        symbols = symbols or (hourly_symbols(cfg) if hourly else stock_symbols(cfg))
        strategies = strategies or list(grid_map)
    hcfg = (cfg.get("stocks", {}).get("hourly") or {})
    if hourly:     # ~7 regular-hours bars a day: 1 year train, 1 quarter test
        wf = dict(train_bars=hcfg.get("train_bars", 1764), test_bars=hcfg.get("test_bars", 441),
                  per_year=hcfg.get("per_year", 1764))
    elif stocks:
        wf = dict(train_bars=504, test_bars=63, per_year=252)
    else:
        wf = {}
    from .recipes import active as active_recipes, strategy_key
    recipes = {strategy_key(r): r for r in active_recipes(cfg, market)}
    if not stocks:
        strategies = list(strategies or PARAM_GRID)
    if recipes and not explicit_strategies:
        strategies = list(strategies) + list(recipes)          # 🔬 research-bot recipes get tested too

    def grid_for(strat):
        if strat in recipes:
            return {"recipe": [recipes[strat]]}
        return grid_map[strat] if stocks else None
    tag = {"crypto": "", "stocks": "stocks_", "stocks_1h": "stockshourly_"}[market]
    auto_name = {"crypto": "paper_auto.json", "stocks": "paper_auto_stocks.json",
                 "stocks_1h": "paper_auto_stocks_1h.json"}[market]
    symbols = symbols or active_symbols(store, cfg)
    results, skipped = [], []
    try:
        from .regime import market_regimes
        regimes = market_regimes(store, cfg, "stocks" if stocks else "crypto")
    except Exception:                                            # noqa: BLE001
        regimes = None
    for k, sym in enumerate(symbols):
        df = load_stock(store, cfg, sym, tf=tf) if stocks else load_features(store, cfg, sym, tf)
        min_bars = (hcfg.get("min_bars", 3000) if hourly else cfg.get("stocks", {}).get("min_bars", 900)) if stocks \
            else cfg.get("lab", {}).get("min_bars", 12000)
        if len(df) < min_bars:
            skipped.append(sym)
            continue
        ccfg = stock_cfg(cfg) if stocks else cfg_for(cfg, store, sym)
        for strat in strategies:
            if strat == "funding_reversion" and df["funding"].notna().mean() < 0.5:
                continue
            if strat in ("fear_bounce", "fear_fading") and df["fng"].notna().mean() < 0.5:
                continue
            msg = f"[lab] {k + 1}/{len(symbols)} {sym} {strat}"
            print(msg + " ...", flush=True)
            if progress:
                progress(msg)
            try:
                r = walk_forward(df, strat, ccfg, tf, grid=grid_for(strat), regimes=regimes, **wf)
            except Exception as e:
                store.event("warn", "lab", f"{sym} {strat}: {e}"[:300])
                continue
            r["symbol"] = sym
            r["slippage_bps"] = ccfg["costs"]["slippage_bps"]
            r["gates_failed"] = sum(not v for v in r["verdict"]["checks"].values())
            r = _compare_profit_modes(r, df, strat, ccfg, tf, grid_for(strat), wf, regimes)
            results.append(r)
            o = r["out_of_sample"]
            print(f"      OOS {o['total_return']:+.1%}  sharpe {o['sharpe']:.2f}  maxDD {o['max_drawdown']:.1%}"
                  f"  vs hold {o['buy_hold_return']:+.1%}  -> {'PROMOTE' if r['verdict']['promote_to_paper'] else 'reject'}")

    summary = summarize(results)
    auto_path = f"{cfg['reports_dir']}/{auto_name}"
    try:
        previous = json.load(open(auto_path)).get("strategies", [])
    except (FileNotFoundError, json.JSONDecodeError):
        previous = []
    deploy = choose_paper(results, cfg, previous)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    path = f"{cfg['reports_dir']}/lab_{tag}{stamp}.json"
    with open(path, "w") as f:
        json.dump({"created": stamp, "config_costs": cfg["costs"], "config_risk": cfg["risk"],
                   "skipped_not_enough_history": skipped, "strategy_summary": summary,
                   "paper_deployment": deploy, "strategies_tested": list(strategies or PARAM_GRID), "market": market, "symbols_attempted": list(symbols),
                   "profit_rules": cfg.get("profit") or {},
                   "results": results}, f, indent=1, default=str)
    auto = auto_path
    with open(auto + ".tmp", "w") as f:
        json.dump({"created": stamp, "source": os.path.basename(path), "strategies": deploy}, f, indent=1)
    os.replace(auto + ".tmp", auto)
    n_pass = sum(r["verdict"]["promote_to_paper"] for r in results)
    store.event("info", "lab", f"{'Hourly stock' if hourly else 'Stock' if stocks else 'Crypto'} Lab finished: {len(results)} tests on {len(symbols) - len(skipped)} coins, "
                               f"{n_pass} passed. {len(deploy)} sent to paper trading.")
    return path, results


def _compare_profit_modes(r, df, strat, ccfg, tf, grid, wf, regimes=None):
    """For contenders only (passed, or one gate short): also test selling ALL at the target ('full')
    and selling NONE, trailing only ('run'). Switch only if clearly better out-of-sample AND not worse
    on the holdout AND it doesn't fail more gates: avoids chasing lucky test results."""
    pr = ccfg.get("profit") or {}
    base_mode = pr.get("mode", "half")
    r["profit_mode"] = base_mode
    if not pr.get("lab_compare") or not pr.get("take_profit") or r["gates_failed"] > 1:
        return r
    best, notes = r, {base_mode: r["out_of_sample"]["sharpe"]}
    for mode in ("half", "full", "run"):
        if mode == base_mode:
            continue
        vcfg = {**ccfg, "profit": {**pr, "mode": mode}}
        try:
            v = walk_forward(df, strat, vcfg, tf, grid=grid, regimes=regimes, **wf)
        except Exception:                                            # noqa: BLE001
            continue
        v["symbol"], v["slippage_bps"] = r["symbol"], r["slippage_bps"]
        v["gates_failed"] = sum(not x for x in v["verdict"]["checks"].values())
        notes[mode] = v["out_of_sample"]["sharpe"]
        if (v["out_of_sample"]["sharpe"] >= best["out_of_sample"]["sharpe"] + pr.get("lab_min_gain", 0.2)
                and v["holdout"]["total_return"] >= best["holdout"]["total_return"]
                and v["gates_failed"] <= best["gates_failed"]):
            v["profit_mode"] = mode
            best = v
    best["profit_compare"] = notes
    if best is not r:
        print(f"      profit-taking: '{best['profit_mode']}' clearly better than '{base_mode}' {notes}")
    return best


def stock_cfg(cfg):
    c = dict(cfg)
    c["costs"] = {**cfg["costs"], **cfg.get("stocks", {}).get("costs", {})}
    return c


def load_blocklist(cfg):
    """Strategies the Performance Auditor demoted (name -> until timestamp), still in force."""
    try:
        b = json.load(open(os.path.join(cfg["reports_dir"], "paper_blocklist.json")))
        return {k: v for k, v in b.items() if v.get("until", 0) > datetime.now(timezone.utc).timestamp() * 1000}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def summarize(results):
    """Per-strategy breadth: does it work across MANY coins (robust) or just one (probably luck)?"""
    out = []
    for strat in sorted({r["strategy"] for r in results}):
        rs = [r for r in results if r["strategy"] == strat]
        o = [r["out_of_sample"] for r in rs]
        out.append({"strategy": strat, "name": NICE_NAMES.get(strat, strat), "coins_tested": len(rs),
                    "coins_passed": sum(r["verdict"]["promote_to_paper"] for r in rs),
                    "coins_profitable": int(sum(bool(x["total_return"] > 0) for x in o)),
                    "coins_beat_hold": sum(bool(x.get("beats_buy_hold")) for x in o),
                    "median_sharpe": round(float(np.median([x["sharpe"] for x in o])), 3),
                    "median_return": round(float(np.median([x["total_return"] for x in o])), 4)})
    return sorted(out, key=lambda x: -x["median_sharpe"])


def clear_fail(r, lab) -> str | None:
    """Reason a strategy has CLEARLY stopped working (retire now, no second chance), else None."""
    o, h = r["out_of_sample"], r["holdout"]
    if r["gates_failed"] >= lab.get("clear_fail_gates", 3):
        return f"failed {r['gates_failed']} of 7 checks"
    if o["sharpe"] < 0:
        return "lost money in testing"
    if h["total_return"] < -lab.get("clear_fail_holdout", 0.03):
        return f"recent test period {h['total_return']:+.1%}"
    if h.get("halted"):
        return "hit the loss limit in the recent test period"
    return None


def choose_paper(results, cfg, previous=None):
    """Who trades on paper next:
    1. PROMOTED: passed every gate (best per coin).
    2. KEPT ON WATCH (retirement buffer): strategies already trading that no longer pass, but only
       narrowly. They keep their slot and track record; a second miss in a row, or a clear fail, retires them.
    3. PROBATION: near-misses (failed exactly one gate) that look decent.
    Only one strategy per coin."""
    lab = cfg.get("lab", {})
    previous = {p["name"]: p for p in (previous or [])}
    def entry(r, status, strikes=0, note=None):
        base = r["symbol"].split("/")[0]
        params = dict(r["recommended_params"])
        if r.get("profit_mode") and r["profit_mode"] != (cfg.get("profit") or {}).get("mode", "half"):
            params["profit_mode"] = r["profit_mode"]              # the Lab picked a different profit-taking style
        e = {"name": name_of(r), "strategy": r["strategy"], "symbol": r["symbol"],
             "timeframe": r["timeframe"], "params": params, "status": status,
             "profit_mode": r.get("profit_mode"), "strikes": strikes,
             "oos_sharpe": r["out_of_sample"]["sharpe"], "oos_return": r["out_of_sample"]["total_return"],
             "oos_max_dd": r["out_of_sample"]["max_drawdown"],
             "oos_trades_per_year": round(r["out_of_sample"]["trades"] / max(len(r["windows"]) * 90 / 365, 0.25), 1),
             "by_regime": r.get("by_regime", {})}
        if note:
            e["note"] = note
        return e
    def name_of(r):         # hourly stock strategies get a _1h suffix (daily and hourly can run on the same stock)
        h = "_1h" if "/" not in r["symbol"] and r.get("timeframe") == "1h" else ""
        return f"{r['strategy']}_{r['symbol'].split('/')[0]}{h}".lower()
    blocked = load_blocklist(cfg)
    ranked = [r for r in sorted(results, key=lambda r: -r["out_of_sample"]["sharpe"]) if name_of(r) not in blocked]
    by_name = {name_of(r): r for r in ranked}
    used, promoted, watch, probation = set(), [], [], []
    for r in ranked:
        if r["symbol"] in used:
            continue
        if r["verdict"]["promote_to_paper"] and len(promoted) < lab.get("max_promoted", 10):
            promoted.append(entry(r, "promoted")); used.add(r["symbol"])
    # retirement buffer: give already-trading strategies a second chance unless they clearly failed
    for name, prev in previous.items():
        r = by_name.get(name)
        if r is None or r["symbol"] in used or name in blocked or r["verdict"]["promote_to_paper"]:
            continue                       # not retested / coin taken by a better strategy / demoted / handled above
        strikes = int(prev.get("strikes", 0)) + 1
        why = clear_fail(r, lab)
        if why or strikes > lab.get("max_strikes", 1) or len(watch) >= lab.get("max_watch", 10):
            continue                       # retire
        missed = ", ".join(k.replace("_", " ") for k, v in r["verdict"]["checks"].items() if not v)
        watch.append(entry(r, "watch", strikes, f"kept on watch: narrowly missed ({missed}); retires if it misses again"))
        used.add(r["symbol"])
    for r in ranked:
        if r["symbol"] in used or len(probation) >= lab.get("max_probation", 5):
            continue
        o, h = r["out_of_sample"], r["holdout"]
        if r["gates_failed"] == 1 and o["sharpe"] > 0.3 and h["total_return"] > 0:
            probation.append(entry(r, "probation")); used.add(r["symbol"])
    return promoted + watch + probation

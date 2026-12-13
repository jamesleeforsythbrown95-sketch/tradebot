"""Scoreboard: rates every paper strategy's live profit / loss with a simple grade.

Grade (needs at least 3 completed trades, otherwise 'Too early'):
  A  return > +5%  and worst fall better than -8%
  B  return > +2%
  C  return >= 0%
  D  return > -3%
  F  worse than -3%
The grade is about LIVE paper results only. Shadow = trades a safety rule blocked, tracked
as if they'd happened (supporting evidence only; slightly optimistic). 'Lab' shows how the same idea did in testing."""
import json
import os

import pandas as pd

from .stocks import exchange_for
from .config import AUTO_FILES
from .storage import Store
from .strategies import NICE_NAMES
from .trades import round_trips

STATUS = {0: "active", 1: "halted", 2: "retired"}


def grade(ret, dd, trades):
    if trades < 3:
        return "Too early"
    if ret > 0.05 and dd > -0.08:
        return "A"
    return "B" if ret > 0.02 else "C" if ret >= 0 else "D" if ret > -0.03 else "F"


def _meta(cfg):
    meta = {}
    for fname in AUTO_FILES:
        try:
            for s in json.load(open(os.path.join(cfg["reports_dir"], fname)))["strategies"]:
                meta[s["name"]] = s
        except (FileNotFoundError, json.JSONDecodeError, KeyError):
            pass
    for e in cfg["paper"].get("experimental") or []:
        for sym in e["symbols"]:
            tag = f"_{e['tag']}" if e.get("tag") else ""
            meta[f"exp_{e['strategy']}_{sym.split('/')[0]}{tag}".lower()] = {"strategy": e["strategy"], "status": "experimental",
                                                                             "tag": e.get("tag")}
    return meta


def scoreboard(store: Store, cfg, include_retired=False) -> pd.DataFrame:
    start = float(cfg["paper"]["starting_cash"])
    meta = _meta(cfg)
    pf = store.query("SELECT * FROM portfolio")
    fills = store.query("SELECT strategy, ts, side, price, fee, qty FROM fills ORDER BY id")
    shadows = store.query("SELECT strategy, ret, exit_ts, kind FROM shadow")
    if "kind" not in shadows:
        shadows["kind"] = "rule"
    rows = []
    for p in pf.itertuples():
        if p.halted == 2 and not include_retired:
            continue
        t = store.ticker(exchange_for(cfg, p.symbol), p.symbol)
        px = t[1] if t and t[1] else (p.entry_price or 0)
        eq = p.cash + p.qty * px
        ret = eq / start - 1
        curve = store.query("SELECT equity FROM equity WHERE strategy=? ORDER BY ts", (p.strategy,)).equity
        dd = float((curve / curve.cummax() - 1).min()) if len(curve) else 0.0
        f = fills[fills.strategy == p.strategy]
        trade_rets = round_trips(f)
        m = meta.get(p.strategy, {})
        key = m.get("strategy") or p.strategy.rsplit("_", 1)[0]
        rows.append({
            "Strategy": ("🔬 " + ((m.get("params") or {}).get("recipe") or {}).get("name", key)) if key.startswith("recipe_") else
                        NICE_NAMES.get(key, key) + (" (no profit-taking)" if m.get("tag") == "hold"
                                                    else " (hourly)" if p.strategy.endswith("_1h") else ""), "Coin": p.symbol.split("/")[0],
            "Market": "Stocks" if "/" not in p.symbol else "Crypto", "Lane": m.get("status", "manual"),
            "Status": STATUS.get(p.halted, "?") + (" · holding" if p.qty > 0 else ""),
            "P&L $": eq - start, "P&L %": ret, "Trades": len(trade_rets),
            "Win rate": (sum(r > 0 for r in trade_rets) / len(trade_rets)) if trade_rets else None,
            "Avg trade": (sum(trade_rets) / len(trade_rets)) if trade_rets else None,
            "Best": max(trade_rets) if trade_rets else None, "Worst": min(trade_rets) if trade_rets else None,
            "Worst fall": dd, "Grade": grade(ret, dd, len(trade_rets)),
            "Shadow trades": int(((shadows.strategy == p.strategy) & shadows.exit_ts.notna()).sum()),
            "Shadow avg": shadows[(shadows.strategy == p.strategy) & shadows.ret.notna()].ret.mean()
            if ((shadows.strategy == p.strategy) & shadows.ret.notna()).any() else None,
            "Shadow open": int(((shadows.strategy == p.strategy) & shadows.exit_ts.isna()).sum()),
            # the strategy's own record: real paper trades + trades it only missed because the
            # paper portfolio was full (those say nothing about the strategy). Used for the real-money bar.
            "Record trades": len(trade_rets) + len(lim := shadows[(shadows.strategy == p.strategy) & (shadows.kind == "limit")
                                                                  & shadows.ret.notna()].ret.tolist()),
            "Record wins": sum(r > 0 for r in trade_rets) + sum(r > 0 for r in lim),
            "Lab Sharpe": m.get("oos_sharpe"), "name": p.strategy})
    df = pd.DataFrame(rows)
    if not df.empty:
        df = df.sort_values(["P&L %"], ascending=False).reset_index(drop=True)
    return df


def scoreboard_text(store: Store, cfg, top=None) -> str:
    sb = scoreboard(store, cfg)
    if sb.empty:
        return "No strategies yet."
    lines = []
    for i, r in enumerate(sb.head(top or len(sb)).to_dict("records"), 1):
        wr = f"{r['Win rate']:.0%} wins" if r["Trades"] else "no trades yet"
        sh = ""
        if r["Shadow trades"] or r["Shadow open"]:
            avg = f", avg {r['Shadow avg']:+.2%}" if r["Shadow avg"] is not None and r["Shadow avg"] == r["Shadow avg"] else ""
            sh = f" · 👻 shadow: {r['Shadow trades']} closed{avg}" + (", 1 open" if r["Shadow open"] else "")
        rec = (f" · record incl. portfolio-full trades: {r['Record trades']} ({r['Record wins']} won)"
               if r["Record trades"] != r["Trades"] else "")
        lines.append(f"{i}. [{r['Grade']}] {r['Strategy']} on {r['Coin']} ({r['Lane']}): {r['P&L %']:+.2%} "
                     f"(${r['P&L $']:+,.0f}) · {r['Trades']} trades, {wr} · worst fall {r['Worst fall']:.1%}{sh}{rec}")
    return "\n".join(lines)

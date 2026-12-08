"""Performance Auditor: the 'learn from mistakes' teammate.

Daily, it compares every paper strategy's LIVE behaviour with what the Lab's testing predicted.
A strategy that behaves much worse than tested is demoted (closed, retired, and blocked from
being re-selected for 30 days), and you get a Telegram message saying why. Strategies that
hold up get flagged as 'ready for your review'. It can only REMOVE strategies from paper
trading, never add risk or move anything to real money."""
import json
import os
from datetime import datetime, timezone

from . import alerts
from .backtest import load_blocklist
from .storage import Store, now_ms

DAY = 86_400_000


def _auto(cfg):
    try:
        out = {}
        for fname in ("paper_auto.json", "paper_auto_stocks.json"):
            path = os.path.join(cfg["reports_dir"], fname)
            if os.path.exists(path):
                out.update({s["name"]: s for s in json.load(open(path))["strategies"]})
        return out
    except (json.JSONDecodeError, KeyError):
        return {}


def audit(store: Store, cfg) -> dict:
    a = cfg.get("auditor", {})
    start = float(cfg["paper"]["starting_cash"])
    auto = _auto(cfg)
    pf = store.query("SELECT * FROM portfolio WHERE halted != 2")
    fills = store.query("SELECT strategy, ts, side, price FROM fills ORDER BY id")
    rows, demote = [], []
    for p in pf.itertuples():
        meta = auto.get(p.strategy)
        if not meta:
            continue
        eq = store.query("SELECT ts, equity FROM equity WHERE strategy=? ORDER BY ts", (p.strategy,))
        if eq.empty:
            continue
        days = (now_ms() - eq.ts.iloc[0]) / DAY
        live_ret = eq.equity.iloc[-1] / start - 1
        live_dd = float((eq.equity / eq.equity.cummax() - 1).min())
        f = fills[fills.strategy == p.strategy]
        buys, sells = f[f.side == "buy"].price.tolist(), f[f.side == "sell"].price.tolist()
        n = len(sells)
        wins = sum(s > b for b, s in zip(buys, sells))
        exp_dd = meta.get("oos_max_dd") or -0.2
        exp_trades = (meta.get("oos_trades_per_year") or 0) * days / 365
        reason, verdict = None, "on track"
        if live_dd < 1.5 * exp_dd and live_dd < -a.get("min_dd_to_act", 0.05):
            reason = f"fell {live_dd:.1%} live vs {exp_dd:.1%} worst in testing"
        elif n >= a.get("min_trades", 10) and live_ret < 0 and wins / n < 0.3:
            reason = f"{wins}/{n} winning trades and {live_ret:+.1%} live"
        elif meta.get("status") == "probation" and days >= a.get("probation_days", 60) and live_ret <= 0:
            reason = f"{days:.0f} days on probation without making money"
        elif days >= 56 and n >= 20 and live_ret > 0:
            verdict = "READY FOR YOUR REVIEW (8+ weeks, 20+ trades, profitable)"
        elif days >= 14 and exp_trades >= 4 and n == 0:
            verdict = f"quiet: 0 trades vs ~{exp_trades:.0f} expected (market may not suit it right now)"
        if reason:
            verdict = "DEMOTED: " + reason
            demote.append((p.strategy, reason))
        rows.append({"strategy": p.strategy, "symbol": p.symbol, "status": meta.get("status"), "days": round(days, 1),
                     "trades": n, "wins": wins, "live_return": round(live_ret, 4), "live_max_dd": round(live_dd, 4),
                     "expected_max_dd": exp_dd, "expected_trades_so_far": round(exp_trades, 1), "verdict": verdict})

    if demote:
        path = os.path.join(cfg["reports_dir"], "paper_blocklist.json")
        block = load_blocklist(cfg)
        until = now_ms() + a.get("block_days", 30) * DAY
        for name, reason in demote:
            block[name] = {"until": until, "reason": reason}
            store.event("risk", "auditor", f"Demoted {name}: {reason}")
        with open(path, "w") as f:
            json.dump(block, f, indent=1)
        alerts.send("🧑‍⚖️ Performance Auditor demoted:\n" + "\n".join(f"• {n}: {r}" for n, r in demote)
                    + "\n\nThey're closed and won't be re-selected for 30 days.")
    out = {"ts": now_ms(), "rows": rows, "demoted": [n for n, _ in demote]}
    with open(os.path.join(cfg["reports_dir"], "audit.json"), "w") as f:
        json.dump(out, f, indent=1)
    store.event("info", "auditor", f"Audit done: {len(rows)} strategies checked, {len(demote)} demoted")
    return out


def latest_audit(cfg):
    try:
        return json.load(open(os.path.join(cfg["reports_dir"], "audit.json")))
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def maybe_audit(store: Store, cfg):
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if store.control("audit_done") != today:
        store.set_control("audit_done", today)
        audit(store, cfg)

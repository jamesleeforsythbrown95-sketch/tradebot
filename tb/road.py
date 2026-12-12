"""🏁 Road to real money: for every strategy on the money side, how close it is to deserving real money.

Checks (all must pass):
  1. On the money side (passed every Lab test) and never moved off by the give-back limit
  2. 30+ finished trades in its record (real paper trades + trades missed only because the portfolio was full)
  3. Grade B or better
  4. Live results match the Lab (auditor: on track)
  5. Not luck: average trade return is clearly above zero (t-statistic >= 2, needs 10+ trades)
  6. Best of its separate-bet group (no doubling up on one bet)
  7. Re-tested with your broker's real fees: manual step once a broker is chosen
"""
import json
import math

from .storage import Store

TARGET_TRADES = 30
GOOD_GRADES = ("A", "B")


def luck_test(rets, min_trades=10, t_needed=2.0):
    """(status, t): 'pass' if the average trade is clearly above zero, 'fail' if not (yet), 'wait' if too few."""
    n = len(rets)
    if n < min_trades:
        return "wait", None
    mean = sum(rets) / n
    var = sum((r - mean) ** 2 for r in rets) / (n - 1) if n > 1 else 0.0
    if var <= 0:
        return ("pass" if mean > 0 else "fail"), None
    t = mean / math.sqrt(var / n)
    return ("pass" if t >= t_needed else "fail"), round(t, 2)


def road(store: Store, cfg) -> list[dict]:
    from .auditor import latest_audit
    from .lanes import PASSED, bets, segments
    from .scoreboard import scoreboard
    from .trades import round_trips

    seg = segments(store, (PASSED,))
    if seg.empty:
        return []
    live = seg[seg.end_ts.isna()]
    if live.empty:
        return []
    sb = scoreboard(store, cfg)
    sb = sb.set_index("name") if not sb.empty else sb
    pf = store.query("SELECT strategy, symbol, cash, qty, entry_price FROM portfolio")
    sym = dict(zip(pf.strategy, pf.symbol))
    fills = store.query("SELECT strategy, side, qty, price, fee FROM fills ORDER BY id")
    shadows = store.query("SELECT strategy, ret, kind FROM shadow WHERE ret IS NOT NULL")
    if "kind" not in shadows:
        shadows["kind"] = "rule"
    audit = {r["strategy"]: r.get("verdict") for r in ((latest_audit(cfg) or {}).get("rows") or [])}
    demoted = json.loads(store.control("passed_demoted", "{}") or "{}")
    groups = bets(store, cfg, [sym[n] for n in live.strategy if n in sym])
    group_of = {s: g for g in groups for s in g}

    out = []
    for r in live.itertuples():
        name = r.strategy
        row = sb.loc[name] if (not sb.empty and name in sb.index) else None
        rets = round_trips(fills[fills.strategy == name]) + \
            shadows[(shadows.strategy == name) & (shadows.kind == "limit")].ret.tolist()
        n = len(rets)
        grade = row["Grade"] if row is not None else "Too early"
        luck, t = luck_test(rets)
        verdict = audit.get(name)
        # passed-lane result so far (balance change since joining, open trades included)
        p = pf[pf.strategy == name]
        eq = float(p.cash.iloc[0] + p.qty.iloc[0] * (p.entry_price.iloc[0] or 0)) if len(p) else r.start_eq
        result = eq - r.start_eq
        checks = [
            {"name": "On the money side", "ok": name not in demoted, "note": "passed every Lab test"},
            {"name": f"{TARGET_TRADES}+ finished trades", "ok": n >= TARGET_TRADES, "note": f"{n}/{TARGET_TRADES}"},
            {"name": "Grade B or better", "ok": grade in GOOD_GRADES, "note": grade},
            {"name": "Live matches the Lab", "ok": verdict == "on track", "note": verdict or "not audited yet"},
            {"name": "Not luck", "ok": luck == "pass",
             "note": {"wait": "needs 10+ trades", "pass": f"t = {t}" if t is not None else "all winners",
                      "fail": f"not yet (t = {t}, needs 2)" if t is not None else "not yet"}[luck]},
            {"name": "Its own bet", "ok": None, "note": ""},
            {"name": "Tested with your broker's fees", "ok": None, "note": "when a broker is chosen"},
        ]
        out.append({"name": name, "symbol": sym.get(name, ""), "trades": n, "target": TARGET_TRADES,
                    "wins": sum(x > 0 for x in rets), "grade": grade, "result": round(result, 2),
                    "progress": round(min(n / TARGET_TRADES, 1.0), 3), "checks": checks,
                    "group": [x.split("/")[0] for x in group_of.get(sym.get(name, ""), [])]})
    # separate bets: within a group, only the best result so far counts as "its own bet"
    by_group = {}
    for o in out:
        by_group.setdefault(tuple(o["group"]), []).append(o)
    for g, members in by_group.items():
        best = max(members, key=lambda o: (o["trades"] >= 3, o["result"]))
        for o in members:
            c = o["checks"][5]
            if len(members) == 1:
                c.update(ok=True, note="no overlap")
            else:
                others = [m["symbol"].split("/")[0] for m in members if m is not o]
                c.update(ok=o is best, note=("best of its group" if o is best else "same bet as " + ", ".join(others)))
    for o in out:
        done = sum(1 for c in o["checks"] if c["ok"])
        o["checks_passed"] = done
        o["ready"] = all(c["ok"] for c in o["checks"][:6])          # broker fees is a manual last step
    return sorted(out, key=lambda o: (-o["checks_passed"], -o["progress"], -o["result"]))


def road_text(store, cfg, top=8) -> list[str]:
    rows = road(store, cfg)
    if not rows:
        return ["No strategies on the money side yet."]
    lines = []
    for o in rows[:top]:
        miss = [c["name"] + (f" ({c['note']})" if c["note"] else "") for c in o["checks"] if c["ok"] is False]
        lines.append(f"{'✅ READY (broker fees last)' if o['ready'] else '⏳'} {o['name']}: {o['trades']}/{o['target']} trades, "
                     f"grade {o['grade']}, result ${o['result']:+,.0f} · {o['checks_passed']}/7 checks"
                     + (f" · missing: {'; '.join(miss)}" if miss else ""))
    return lines

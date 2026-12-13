"""Plain-text reports: a detailed one to paste into Claude for analysis, and a short
daily summary for Telegram. Contains NO passwords, keys or tokens."""
import glob
import json
import os
from datetime import datetime
from zoneinfo import ZoneInfo

from .config import AUTO_FILES
from .storage import Store, now_ms
from .strategies import NICE_NAMES
from .trades import round_trips

DAY = 86_400_000
STATUS = {0: "active", 1: "HALTED", 2: "retired"}


def _auto(cfg):
    try:
        out = {}
        for fname in AUTO_FILES:
            path = os.path.join(cfg["reports_dir"], fname)
            if os.path.exists(path):
                out.update({s["name"]: s for s in json.load(open(path))["strategies"]})
        return out
    except (json.JSONDecodeError, KeyError):
        return {}


def _latest_lab(cfg):
    files = sorted(glob.glob(f"{cfg['reports_dir']}/lab_2*.json"))
    if not files:
        return None, None
    try:
        return json.load(open(files[-1])), os.path.getmtime(files[-1])
    except json.JSONDecodeError:
        return None, None


def _price(store, cfg, sym, fallback):
    from .stocks import exchange_for
    t = store.ticker(exchange_for(cfg, sym), sym)
    return t[1] if t and t[1] else fallback


def gather(store: Store, cfg: dict, hours: int = 24) -> dict:
    now, since = now_ms(), now_ms() - hours * 3_600_000
    start = float(cfg["paper"]["starting_cash"])
    from .scoreboard import _meta
    auto = {**_meta(cfg), **_auto(cfg)}
    pf = store.query("SELECT * FROM portfolio")
    fills = store.query("SELECT * FROM fills ORDER BY id")
    eq_then = store.query("SELECT e.strategy, e.equity FROM equity e JOIN (SELECT strategy, MAX(ts) m FROM equity "
                          "WHERE ts <= ? GROUP BY strategy) x ON e.strategy = x.strategy AND e.ts = x.m", (since,))
    then = dict(zip(eq_then.strategy, eq_then.equity))

    strats = []
    for r in pf.itertuples():
        px = _price(store, cfg, r.symbol, r.entry_price or 0)
        eq = r.cash + r.qty * px
        f = fills[fills.strategy == r.strategy]
        trade_rets = round_trips(f)
        meta = auto.get(r.strategy, {})
        key = meta.get("strategy") or r.strategy.rsplit("_", 1)[0]
        strats.append({"name": r.strategy, "kind": NICE_NAMES.get(key, key), "coin": r.symbol.split("/")[0],
                       "status": STATUS.get(r.halted, "?"), "lab_status": meta.get("status", "-"),
                       "params": meta.get("params"), "equity": eq, "pnl": eq - start,
                       "pnl_period": eq - then.get(r.strategy, start), "holding": r.qty > 0,
                       "entry": r.entry_price, "price": px, "stop": r.stop,
                       "trades": len(trade_rets), "wins": sum(t > 0 for t in trade_rets),
                       "trades_period": int((f.ts >= since).sum())})

    recent = fills[fills.ts >= since]
    events = store.query("SELECT ts, level, source, message FROM events WHERE ts >= ? ORDER BY id", (since,))
    hb = store.query("SELECT service, ts FROM heartbeats")
    lab, lab_mtime = _latest_lab(cfg)
    return {"now": now, "hours": hours, "start": start, "strats": strats, "recent_fills": recent,
            "events": events, "heartbeats": hb, "lab": lab, "lab_mtime": lab_mtime,
            "coins": len(store.universe()), "kill": store.control("kill_switch", "0") == "1",
            "lab_status": store.control("lab_status", "idle")}


def bear_performers(cfg, top=6, min_trades=8):
    """From the latest crypto + stock Lab runs: tests that made money in past BEAR markets
    (out-of-sample + holdout trades entered while the market was in a downtrend)."""
    rows = []
    for pat in ("lab_2*.json", "lab_stocks_*.json"):
        files = sorted(glob.glob(f"{cfg['reports_dir']}/{pat}"))
        if not files:
            continue
        try:
            lab = json.load(open(files[-1]))
        except (json.JSONDecodeError, OSError):
            continue
        for r in lab.get("results", []):
            b = (r.get("by_regime") or {}).get("bear")
            if b and b["trades"] >= min_trades and b["avg"] > 0:
                rows.append({"asset": r["symbol"].split("/")[0], "strategy": r["strategy"], **b,
                             "passed": r["verdict"]["promote_to_paper"]})
    return sorted(rows, key=lambda x: -x["avg"] * min(x["trades"], 30))[:top]


def _regime_lines(store, cfg) -> list[str]:
    try:
        from .regime import EMOJI, current
        from .trades import trips_by_regime
        cr, st = current(store, cfg, "crypto"), current(store, cfg, "stocks")
        out = ["", "== 🐂🐻 MARKET CONDITIONS ==",
               f"Now: crypto {EMOJI.get(cr, '')} {cr or 'unknown'} · stocks {EMOJI.get(st, '')} {st or 'unknown'} "
               f"(bull = above a rising 200-day average, bear = below a falling one)"]
        fills = store.query("SELECT strategy, side, qty, price, fee, regime FROM fills ORDER BY id")
        agg = {}
        for _, g in fills.groupby("strategy"):
            for reg, rets in trips_by_regime(g).items():
                agg.setdefault(reg, []).extend(rets)
        if agg:
            out.append("Live finished trades by condition when bought: " + " · ".join(
                f"{k}: {len(v)} trades, {sum(x > 0 for x in v)} won, avg {sum(v) / len(v):+.2%}" for k, v in sorted(agg.items())))
        best = bear_performers(cfg)
        if best:
            out.append("Held up in past bear markets (Lab history, out-of-sample):")
            out += [f"  {b['asset']} {NICE_NAMES.get(b['strategy'], b['strategy'])}: {b['trades']} bear trades, "
                    f"{b['win_rate']:.0%} won, avg {b['avg']:+.2%}{' · PASSED' if b['passed'] else ''}" for b in best]
        return out
    except Exception as e:                                       # noqa: BLE001
        return ["", f"(market conditions unavailable: {type(e).__name__})"]


def _bets_line(store, cfg, seg) -> str:
    from .lanes import bets
    live = seg[seg.end_ts.isna()].strategy.tolist() if not seg.empty else []
    pf = store.query("SELECT strategy, symbol FROM portfolio")
    sym = dict(zip(pf.strategy, pf.symbol))
    groups = bets(store, cfg, [sym[n] for n in live if n in sym]) if live else []
    same = [" + ".join(x.split("/")[0] for x in g) for g in groups if len(g) > 1]
    return (f"Separate bets among passed strategies: {len(groups)} (assets that move together count once)"
            + (f" · same bet: {' | '.join(same)}" if same else ""))


def _lanes_lines(store, cfg) -> list[str]:
    """💰 passed strategies (the system's real result, results of leavers locked in) vs 🧪 testing area."""
    try:
        from .lanes import PASSED, lane_series, lane_trades, segments
        P = lane_series(store, (PASSED,), points=50)
        T = lane_series(store, ("watch", "probation", "experimental", "pinned"), points=50, exclude_retired=True)
        n, wins, rets = lane_trades(store, (PASSED,))
        seg = segments(store, (PASSED,))
        since = _t(int(seg.start_ts.min()), fmt="%d %b") if not seg.empty else "-"
        demoted = json.loads(store.control("passed_demoted", "{}") or "{}")
        out = ["", "== 💰 PASSED STRATEGIES (the system's real result, tracked since " + since + ") ==",
               f"Result: ${P['live'] + P['locked']:+,.2f} · still passed: ${P['live']:+,.2f} ({P['active']} strategies)"
               f" · locked in from ones that left: ${P['locked']:+,.2f}",
               f"Finished trades while passed: {n} · won {wins}" + (f" · avg {sum(rets) / n:+.2%}" if n else ""),
               f"Moved off the money side by the give-back limit (all time): {len(demoted)}",
               _bets_line(store, cfg, seg),
               f"🧪 Testing area (watch/probation/experiments, active only): ${T['live'] + T['locked']:+,.2f} ({T['active']} strategies)"]
        return out
    except Exception as e:                                       # noqa: BLE001
        return ["", f"(passed-strategies section unavailable: {type(e).__name__})"]


def code_version() -> str:
    """Deployed git commit, read straight from .git (no git binary needed in the container)."""
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".git")
    try:
        head = open(os.path.join(root, "HEAD")).read().strip()
        if head.startswith("ref: "):
            ref = head[5:]
            p = os.path.join(root, ref)
            if os.path.exists(p):
                return open(p).read().strip()[:7]
            for line in open(os.path.join(root, "packed-refs")):
                if line.strip().endswith(ref):
                    return line[:7]
        return head[:7]
    except OSError:
        return "unknown"


def _t(ms, tz="Pacific/Auckland", fmt="%d %b %H:%M"):
    return datetime.fromtimestamp(ms / 1000, ZoneInfo(tz)).strftime(fmt)


def claude_report(store: Store, cfg: dict, hours: int = 24) -> str:
    """Detailed report for pasting into Claude."""
    d = gather(store, cfg, hours)
    s = d["strats"]
    live = [x for x in s if x["status"] != "retired"]
    L = [f"TRADEBOT REPORT · {_t(d['now'], fmt='%a %d %b %Y %H:%M')} NZT · last {hours}h · PAPER MODE",
         "",
         "== SYSTEM ==",
         f"Code version: {code_version()} · Kill switch: {'ON' if d['kill'] else 'off'} · Coins followed: {d['coins']} · Lab: {d['lab_status']}"]
    for r in d["heartbeats"].itertuples():
        L.append(f"  {r.service}: last heartbeat {max(0, d['now'] - r.ts) / 60000:.0f} min ago")

    tot = sum(x["pnl"] for x in live)
    ret_pnl = sum(x["pnl"] for x in s if x["status"] == "retired")
    per = sum(x["pnl_period"] for x in live)
    L += ["", "== PORTFOLIO ==",
          f"Total P&L (active strategies): ${tot:,.2f} ({tot / (d['start'] * max(len(live), 1)):+.2%} of ${d['start'] * len(live):,.0f})"
          f" · retired experiments, not counted: ${ret_pnl:,.2f}",
          f"P&L last {hours}h: ${per:,.2f}",
          f"Strategies: {len(live)} running, {len(s) - len(live)} retired · open trades: {sum(x['holding'] for x in s)}"
          f"/{cfg['risk']['max_open_positions']}"]
    L += _lanes_lines(store, cfg)
    L += _regime_lines(store, cfg)
    try:
        from .recipes import load_book
        book = load_book(cfg)
        if book:
            L += ["", "== 🔬 RESEARCH BOT RECIPES =="] + [
                f"[{r.get('status', 'active')}] {r['market']} '{r['name']}' ({r.get('created', '')}): {r.get('idea', '')}"
                + (f" -> passed on {', '.join(r['last_result']['passed_on']) or 'none'}, best Sharpe "
                   f"{r['last_result']['best']['sharpe']:.2f}" if r.get("last_result") else " -> not tested yet")
                for r in book[-12:]]
    except Exception as e:                                       # noqa: BLE001
        L += ["", f"(research section unavailable: {type(e).__name__})"]
    try:
        from .road import road_text
        L += ["", "== 🏁 ROAD TO REAL MONEY (strategies on the money side) =="] + road_text(store, cfg)
    except Exception as e:                                       # noqa: BLE001
        L += ["", f"(road to real money unavailable: {type(e).__name__})"]

    from .scoreboard import scoreboard_text
    L += ["", "== SCOREBOARD (live paper P&L, graded A-F; 'Too early' = under 3 trades) ==", scoreboard_text(store, cfg)]
    L += ["", "== STRATEGIES (paper) =="]
    for x in sorted(s, key=lambda x: -x["pnl"]):
        wr = f"{x['wins']}/{x['trades']} wins" if x["trades"] else "no closed trades"
        pos = (f" · HOLDING entry {x['entry']:.6g} now {x['price']:.6g} ({x['price'] / x['entry'] - 1:+.2%}) stop {x['stop']:.6g}"
               if x["holding"] and x["entry"] else "")
        L.append(f"- {x['name']} [{x['kind']} on {x['coin']}] {x['status']}, lab={x['lab_status']} · "
                 f"P&L ${x['pnl']:,.2f} (last {hours}h ${x['pnl_period']:,.2f}) · {wr}{pos}")
        if x["params"]:
            L.append(f"    params: {json.dumps(x['params'])}")

    L += ["", f"== TRADES (last {hours}h) =="]
    if d["recent_fills"].empty:
        L.append("none")
    for f in d["recent_fills"].itertuples():
        L.append(f"- {_t(f.ts)} {f.side.upper()} {f.symbol} @ {f.price:.6g} · {f.strategy} · {f.reason}")

    sh = store.query("SELECT * FROM shadow WHERE entry_ts >= ? OR exit_ts >= ? OR exit_ts IS NULL ORDER BY id",
                     (d["now"] - hours * 3_600_000, d["now"] - hours * 3_600_000))
    L += ["", f"== SHADOW TRADES (blocked by a safety rule, tracked without money; last {hours}h + open) =="]
    if sh.empty:
        L.append("none")
    for r in sh.itertuples():
        closed = r.exit_ts is not None and r.exit_ts == r.exit_ts                 # NaN = still open
        state = (f"closed {r.ret:+.2%} ({r.exit_reason})" if r.ret == r.ret else f"closed ({r.exit_reason})") if closed else "open"
        L.append(f"- {r.strategy} {r.symbol} entry {r.entry_price:.6g} · {state} · blocked by: {r.blocked_by}")

    lab = d["lab"]
    L += ["", "== LATEST STRATEGY LAB =="]
    if not lab:
        L.append("no Lab runs yet")
    else:
        L.append(f"Run: {_t(d['lab_mtime'] * 1000)} NZT · tests: {len(lab.get('results', []))} · "
                 f"skipped (short history): {len(lab.get('skipped_not_enough_history', []))}")
        for x in lab.get("strategy_summary", []):
            L.append(f"- {x['name']}: passed {x['coins_passed']}/{x['coins_tested']} coins · profitable on "
                     f"{x['coins_profitable']} · beat holding on {x['coins_beat_hold']} · median Sharpe "
                     f"{x['median_sharpe']} · median return {x['median_return']:+.1%}")
        top = sorted(lab.get("results", []), key=lambda r: -r["out_of_sample"]["sharpe"])[:10]
        L.append("Top 10 tests by out-of-sample Sharpe:")
        for r in top:
            o, h = r["out_of_sample"], r["holdout"]
            failed = [k for k, v in r["verdict"]["checks"].items() if v not in (True, "True")]
            L.append(f"  {r['symbol']} {r['strategy']}: OOS {o['total_return']:+.1%} sharpe {o['sharpe']} maxDD "
                     f"{o['max_drawdown']:.1%} trades {o['trades']} vs hold {o.get('buy_hold_return', 0):+.1%} · "
                     f"holdout {h['total_return']:+.1%} · {'PASS' if not failed else 'failed: ' + ', '.join(failed)}")

    try:
        from .correlation import themes
        from .events import _nz, upcoming
        up = upcoming(store, hours=24 * 7)
        L += ["", "== UPCOMING EVENTS (next 7 days) =="]
        L += [f"- {_nz(r.ts)} · {r.title} ({r.detail})" for r in up.itertuples()] or ["none scheduled / not loaded yet"]
        held = store.query("SELECT symbol FROM portfolio WHERE qty > 0").symbol.tolist()
        if held:
            L.append("Open-trade bets (assets that move together are grouped): "
                     + " | ".join(" + ".join(s.split("/")[0] for s in g) for g in themes(store, cfg, held)))
    except Exception as e:
        L.append(f"(events unavailable: {type(e).__name__})")

    sfiles = sorted(glob.glob(f"{cfg['reports_dir']}/lab_stocks_*.json"))
    L += ["", "== STOCK LAB (daily data, US stocks/ETFs) =="]
    if not sfiles:
        L.append("no stock Lab runs yet")
    else:
        sl = json.load(open(sfiles[-1]))
        L.append(f"Run: {_t(os.path.getmtime(sfiles[-1]) * 1000)} NZT · tests: {len(sl.get('results', []))}")
        for x in sl.get("strategy_summary", []):
            L.append(f"- {x['name']}: passed {x['coins_passed']}/{x['coins_tested']} stocks · profitable on "
                     f"{x['coins_profitable']} · beat holding on {x['coins_beat_hold']} · median Sharpe {x['median_sharpe']} "
                     f"· median return {x['median_return']:+.1%}")
        for r in sorted(sl.get("results", []), key=lambda r: -r["out_of_sample"]["sharpe"])[:8]:
            o, h = r["out_of_sample"], r["holdout"]
            failed = [k for k, v in r["verdict"]["checks"].items() if v not in (True, "True")]
            L.append(f"  {r['symbol']} {r['strategy']}: OOS {o['total_return']:+.1%} sharpe {o['sharpe']} maxDD "
                     f"{o['max_drawdown']:.1%} trades {o['trades']} vs hold {o.get('buy_hold_return', 0):+.1%} · "
                     f"holdout {h['total_return']:+.1%} · {'PASS' if not failed else 'failed: ' + ', '.join(failed)}")

    try:
        from .auditor import latest_audit
        from .intel import mood, news_feed, smart_money_table
        m = mood(store, cfg)
        L += ["", "== MARKET INTEL ==",
              f"Fear & Greed: {m['fng']} ({m['label']}), week ago {m['fng_week_ago']} · coins in uptrend: "
              f"{m['breadth']['up']}/{m['breadth']['total']} · {m['verdict']}"]
        for r in smart_money_table(store, [u["symbol"] for u in store.universe()][:8]):
            L.append(f"  {r['symbol']}: top traders {r['top_long']:.0%} long vs crowd {(r['crowd_long'] or 0):.0%} · "
                     f"OI 24h {(r['oi_24h'] or 0):+.1%}")
        nf = news_feed(store, hours=hours, limit=200)
        big = nf[(nf.score.abs() >= 2) | nf.tags.fillna("").str.contains("government")].head(12)
        L.append(f"Headlines: {len(nf)} in period; notable:")
        for r in big.itertuples():
            L.append(f"  {r.score:+d} [{r.tags}] {r.title}")
        aud = latest_audit(cfg)
        if aud:
            L.append("Auditor: " + "; ".join(f"{r['strategy']}: {r['verdict']}" for r in aud["rows"]) if aud["rows"] else "Auditor: nothing to audit yet")
    except Exception as e:
        L.append(f"(intel unavailable: {type(e).__name__})")

    ev = d["events"]
    L += ["", f"== RISK DECISIONS & PROBLEMS (last {hours}h) =="]
    for lvl, name in (("risk", "Risk decisions"), ("warn", "Warnings"), ("error", "Errors")):
        e = ev[ev.level == lvl]
        L.append(f"{name}: {len(e)}")
        for m in e.message.tail(5):
            L.append(f"  - {m[:200]}")
    L += ["", "Config: " + json.dumps({"risk": cfg["risk"], "costs": cfg["costs"]})]
    return "\n".join(L)


def daily_summary(store: Store, cfg: dict) -> str:
    """Short morning recap for Telegram (well under Telegram's 4096-character limit)."""
    d = gather(store, cfg, 24)
    s = d["strats"]
    live = [x for x in s if x["status"] != "retired"]
    per = sum(x["pnl_period"] for x in live)
    tot = sum(x["pnl"] for x in live)
    L = [f"☀️ Tradebot daily summary · {_t(d['now'], fmt='%a %d %b')}", "(paper trading, no real money)", "",
         f"{'📈' if per >= 0 else '📉'} Last 24h (all active): ${per:+,.2f}",
         f"📊 All active strategies: ${tot:+,.2f}",
         f"🤖 {len(live)} {'strategy' if len(live) == 1 else 'strategies'} running · {sum(x['holding'] for x in s)} open trades",
         f"🔁 {len(d['recent_fills'])} trades in the last 24h"]
    try:
        from .lanes import PASSED, lane_series, lane_trades
        P = lane_series(store, (PASSED,), points=20)
        n, wins, _ = lane_trades(store, (PASSED,))
        L.insert(3, f"💰 Passed strategies (the real result): ${P['live'] + P['locked']:+,.2f} · {P['active']} passed · "
                    f"{n} finished trades, {wins} won")
    except Exception:                                            # noqa: BLE001
        pass
    try:
        from .scoreboard import scoreboard_text
        L += ["", "🏅 Scoreboard (top 5):", scoreboard_text(store, cfg, top=5), ""]
    except Exception:
        pass
    movers = sorted([x for x in live if x["pnl_period"]], key=lambda x: -x["pnl_period"])
    if movers:
        b, w = movers[0], movers[-1]
        L.append(f"🏆 Best: {b['kind']} on {b['coin']} (${b['pnl_period']:+,.2f})")
        if w is not b:
            L.append(f"🥶 Worst: {w['kind']} on {w['coin']} (${w['pnl_period']:+,.2f})")
    try:
        from .intel import mood, news_feed
        m = mood(store, cfg)
        if m["fng"] is not None:
            L.append(f"🌡️ Market mood: {m['label']} ({m['fng']}/100)")
        gov = news_feed(store, hours=24, limit=100)
        gov = gov[gov.tags.fillna("").str.contains("government")]
        if len(gov):
            g = gov.iloc[gov.score.abs().argmax()]
            L.append(f"🏛️ Top gov headline: {g.title[:140]}")
    except Exception:
        pass
    try:
        from .events import _nz, upcoming
        up = upcoming(store, hours=36)
        if len(up):
            L.append("📅 Next 36h: " + "; ".join(f"{r.title} {_nz(r.ts)}" for r in up.head(5).itertuples()))
    except Exception:
        pass
    halted = [x for x in live if x["status"] == "HALTED"]
    if halted:
        L.append(f"⚠️ Halted (needs your review): {', '.join(x['name'] for x in halted)}")
    ev = d["events"]
    nerr, nwarn = int((ev.level == "error").sum()), int((ev.level == "warn").sum())
    stale = [r.service for r in d["heartbeats"].itertuples() if d["now"] - r.ts > 10 * 60_000]
    if stale:
        L.append(f"🚨 Not responding: {', '.join(stale)}")
    L.append(f"{'✅ No problems' if not (nerr or nwarn or stale) else f'🔧 {nerr} errors, {nwarn} warnings (see Activity tab)'}")
    if d["kill"]:
        L.append("🛑 Kill switch is ON: no trading")
    if d["lab_mtime"]:
        lab = d["lab"] or {}
        npass = sum(r["verdict"]["promote_to_paper"] for r in lab.get("results", []))
        L.append(f"🧪 Last Lab run: {_t(d['lab_mtime'] * 1000, fmt='%d %b')} · {npass} passed")
    L += ["", "Claude reviews the full report each morning (if the report courier is set up)."]
    return "\n".join(L)


def maybe_send_daily(store: Store, cfg: dict):
    """Called from the paper trader loop: sends the summary once a day at the set local hour."""
    from . import alerts
    a = cfg.get("alerts", {})
    if not a.get("daily_summary", True):
        return
    tz = ZoneInfo(a.get("timezone", "Pacific/Auckland"))
    local = datetime.now(tz)
    today = local.strftime("%Y-%m-%d")
    if local.hour >= a.get("daily_summary_hour", 8) and store.control("daily_summary_sent") != today:
        store.set_control("daily_summary_sent", today)
        if alerts.send(daily_summary(store, cfg)):
            store.event("info", "alerts", "Daily summary sent to Telegram")
        from .publish import publish_report
        publish_report(store, cfg, today)          # full report -> private GitHub repo for Claude's daily review

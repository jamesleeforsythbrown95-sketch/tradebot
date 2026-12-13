"""Tradebot mobile app: a small JSON API + one-page web app (add to your phone's home screen).
Run: uvicorn app.server:app --host 0.0.0.0 --port 8000"""
import glob
import hashlib
import hmac
import json
import os
import sys
import time

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tb import stocks  # noqa: E402
from tb.config import load_config  # noqa: E402
from tb.storage import Store, now_ms  # noqa: E402
from tb.strategies import DESCRIPTIONS, NICE_NAMES  # noqa: E402

cfg = load_config()
store = Store(cfg["db_path"])
HERE = os.path.dirname(os.path.abspath(__file__))
START = float(cfg["paper"]["starting_cash"])
app = FastAPI(docs_url=None, redoc_url=None)

# ------------------------------------------------------------------ auth
QUOTES = " \t\r\n'\"‘’“”"
PW = (os.environ.get("DASHBOARD_PASSWORD") or "").strip(QUOTES)
TOKEN = hmac.new(PW.encode(), b"tradebot-app-v1", hashlib.sha256).hexdigest() if PW else ""
_fails = {"n": 0, "until": 0.0}


def authed(req: Request):
    if not PW:
        return True
    return hmac.compare_digest(req.cookies.get("tb", ""), TOKEN)


@app.middleware("http")
async def guard(req: Request, call_next):
    if req.url.path.startswith("/api/") and req.url.path not in ("/api/login", "/api/logout") and not authed(req):
        return JSONResponse({"error": "login"}, status_code=401)
    return await call_next(req)


@app.post("/api/login")
async def login(req: Request, resp: Response):
    if time.time() < _fails["until"]:
        raise HTTPException(429, "Too many attempts, wait a minute")
    body = await req.json()
    if (body.get("password") or "").strip(QUOTES) != PW:
        _fails["n"] += 1
        if _fails["n"] >= 5:
            _fails.update(n=0, until=time.time() + 60)
        raise HTTPException(401, "Wrong password")
    _fails["n"] = 0
    resp.set_cookie("tb", TOKEN, max_age=90 * 86400, httponly=True, samesite="lax")
    return {"ok": True}


@app.post("/api/logout")
def logout(resp: Response):
    resp.delete_cookie("tb")
    return {"ok": True}


# ------------------------------------------------------------------ helpers
def exch(sym):
    return stocks.exchange_for(cfg, sym)


def price(sym, fallback=None):
    t = store.ticker(exch(sym), sym)
    return t[1] if t and t[1] else fallback


def auto_meta():
    from tb.scoreboard import _meta
    return _meta(cfg)


def kind_of(name, meta):
    m = meta.get(name, {})
    k = m.get("strategy") or name.rsplit("_", 1)[0]
    return k, m.get("status", "manual")


# ------------------------------------------------------------------ endpoints
@app.get("/api/summary")
def summary():
    from tb.intel import mood
    pf = store.query("SELECT * FROM portfolio")
    eq_total = pnl = today = pnl_retired = 0.0
    by_market = {"crypto": 0.0, "stocks": 0.0}
    open_n = {"crypto": 0, "stocks": 0}
    running = 0
    for r in pf.itertuples():
        px = price(r.symbol, r.entry_price or 0)
        eq = r.cash + r.qty * px
        if r.halted == 2:                      # retired experiments: kept out of the headline number
            pnl_retired += eq - START
            continue
        pnl += eq - START
        by_market["stocks" if stocks.is_stock(r.symbol) else "crypto"] += eq - START
        running += 1
        today += eq - (r.day_start_equity or eq)
        if r.qty > 0:
            open_n["stocks" if stocks.is_stock(r.symbol) else "crypto"] += 1
        eq_total += eq
    hb = store.query("SELECT service, ts FROM heartbeats")
    stale = [r.service for r in hb.itertuples() if now_ms() - r.ts > (600_000 if r.service in ("lab", "intel", "stocks") else 180_000)]
    m = mood(store, cfg)
    try:
        from tb.regime import current
        regime = {"crypto": current(store, cfg, "crypto"), "stocks": current(store, cfg, "stocks")}
    except Exception:                                            # noqa: BLE001
        regime = {}
    clock = stocks.market_clock() if stocks.enabled() else {}
    return {"pnl": pnl, "pnl_pct": pnl / (START * max(running, 1)), "capital": START * running, "today": today,
            "pnl_retired": pnl_retired, "by_market": by_market,
            "open": open_n, "max_open": cfg["risk"]["max_open_positions"], "running": running,
            "kill": store.control("kill_switch", "0") == "1", "stale": stale, "mood": m,
            "stock_market_open": bool(clock.get("is_open")), "stock_next_open": clock.get("next_open"),
            "lab_status": store.control("lab_status", "idle"), "regime": regime, "updated": now_ms()}


@app.get("/api/equity")
def equity(days: int = 30):
    import pandas as pd
    since = now_ms() - days * 86_400_000
    # active strategies only (retired experiments are kept out of the headline)
    eq = store.query("SELECT e.ts, e.strategy, e.equity, p.symbol FROM equity e JOIN portfolio p ON p.strategy = e.strategy "
                     "WHERE e.ts >= ? AND p.halted != 2 ORDER BY e.ts", (since,))
    if eq.empty:
        return {"t": [], "pnl": [], "crypto": [], "stocks": [], "pct": [], "btc": [], "spy": []}
    wide = eq.pivot_table(index="ts", columns="strategy", values="equity").ffill()
    wide = wide.iloc[:: max(1, len(wide) // 400)]
    pnl_each = (wide - START).fillna(0)
    sym = dict(zip(eq.strategy, eq.symbol))
    is_stock = [stocks.is_stock(sym[c]) for c in pnl_each.columns]
    st_cols = [c for c, s in zip(pnl_each.columns, is_stock) if s]
    cr_cols = [c for c, s in zip(pnl_each.columns, is_stock) if not s]
    pnl = pnl_each.sum(axis=1)
    capital = START * wide.shape[1]

    def bench(exchange, symbol, tf):
        c = store.candles(exchange, symbol, tf, since_ms=int(wide.index.min()) - 3 * 86_400_000)
        if c.empty:
            return []
        b = c.set_index("ts").close.reindex(wide.index, method="nearest")
        return (100 * (b / b.iloc[0] - 1)).round(3).tolist()
    meta = auto_meta()

    def lines(cols):
        """Per-strategy lines for the market charts: the 6 that moved most (others are flat)."""
        ranked = sorted(cols, key=lambda c: -abs(pnl_each[c].iloc[-1]))[:6]
        out = []
        for c in ranked:
            out.append({"name": _label(c, meta, sym), "v": pnl_each[c].round(2).tolist(),
                        "last": round(float(pnl_each[c].iloc[-1]), 2)})
        return out
    return {"t": [int(x) for x in wide.index], "pnl": pnl.round(2).tolist(),
            "crypto_lines": lines(cr_cols), "stocks_lines": lines(st_cols),
            "n_crypto": len(cr_cols), "n_stocks": len(st_cols),
            "crypto": pnl_each[cr_cols].sum(axis=1).round(2).tolist() if cr_cols else [],
            "stocks": pnl_each[st_cols].sum(axis=1).round(2).tolist() if st_cols else [],
            "pct": (100 * pnl / capital).round(3).tolist(),
            "btc": bench(cfg["exchange"], "BTC/USDT", "1h"), "spy": bench(stocks.EXCHANGE, "SPY", "1d")}


TESTING_LANES = ("watch", "probation", "experimental", "pinned")


def _label(name, meta, sym_of):
    k, _ = kind_of(name, meta)
    if k.startswith("exp_"):
        k = k[4:]
    for nk in sorted(NICE_NAMES, key=len, reverse=True):
        if name.startswith(nk + "_") or name.startswith("exp_" + nk + "_"):
            k = nk
            break
    rec = ((meta.get(name) or {}).get("params") or {}).get("recipe")
    if rec:
        return f"🔬 {rec.get('name', name)} · {sym_of.get(name, '').split('/')[0]}"
    sym = sym_of.get(name, "")
    extra = " (no profit-taking)" if name.endswith("_hold") else " (hourly)" if name.endswith("_1h") else ""
    return f"{NICE_NAMES.get(k, k)}{extra} · {sym.split('/')[0]}"


@app.get("/api/lanes")
def lanes_view():
    """💰 Passed strategies (the system's real result, with retired results locked in) and 🧪 testing area."""
    from tb.lanes import PASSED, lane_series, lane_trades
    meta = auto_meta()
    pf = store.query("SELECT strategy, symbol, halted FROM portfolio")
    sym_of, retired = dict(zip(pf.strategy, pf.symbol)), set(pf[pf.halted == 2].strategy)

    def pack(series, top=6, show_retired=True):
        per = series["per"]
        ranked = sorted(per, key=lambda k: -abs(per[k][-1] if per[k] else 0))[:top]
        lines = []
        for k in ranked:
            name = _label(k, meta, sym_of)
            if k in retired and show_retired:
                name += " (retired, locked in)"
            lines.append({"name": name, "v": per[k], "last": per[k][-1] if per[k] else 0})
        return {"t": series["t"], "total": series["total"], "lines": lines, "n": len(per),
                "live": series["live"], "locked": series["locked"], "active": series["active"],
                "pnl": round(series["live"] + series["locked"], 2)}
    passed = pack(lane_series(store, (PASSED,), start_cash=START))
    n, wins, rets = lane_trades(store, (PASSED,))
    passed.update(trades=n, wins=wins, avg=(sum(rets) / n) if n else None)
    testing = pack(lane_series(store, TESTING_LANES, exclude_retired=True, start_cash=START), show_retired=False)
    from tb.lanes import bets, segments
    seg = segments(store, (PASSED,))
    live_syms = [sym_of[n] for n in seg[seg.end_ts.isna()].strategy if n in sym_of]
    groups = bets(store, cfg, live_syms) if live_syms else []
    passed["bets"] = [[x.split("/")[0] for x in g] for g in groups]
    demoted = json.loads(store.control("passed_demoted", "{}") or "{}")
    return {"passed": passed, "testing": testing, "demoted": len(demoted), "guard": cfg.get("passed_guard", {})}


@app.get("/api/road")
def road_view():
    """🏁 Road to real money for every strategy on the money side."""
    from tb.road import road
    meta = auto_meta()
    pf = store.query("SELECT strategy, symbol FROM portfolio")
    sym_of = dict(zip(pf.strategy, pf.symbol))
    rows = road(store, cfg)
    for r in rows:
        r["label"] = _label(r["name"], meta, sym_of)
    return {"rows": rows}


@app.get("/api/positions")
def positions():
    meta = auto_meta()
    pf = store.query("SELECT * FROM portfolio WHERE qty > 0")
    out = []
    for r in pf.itertuples():
        px = price(r.symbol, r.entry_price)
        k, lane = kind_of(r.strategy, meta)
        out.append({"symbol": r.symbol, "asset": r.symbol.split("/")[0], "market": "stocks" if stocks.is_stock(r.symbol) else "crypto",
                    "strategy": NICE_NAMES.get(k, k), "lane": lane, "entry": r.entry_price, "price": px,
                    "change": px / r.entry_price - 1 if r.entry_price else 0, "stop": r.stop,
                    "value": r.qty * px, "pnl": r.qty * (px - r.entry_price)})
    return out


@app.get("/api/trades")
def trades(limit: int = 40):
    meta = auto_meta()
    f = store.query("SELECT ts, strategy, symbol, side, price, reason FROM fills ORDER BY id DESC LIMIT ?", (limit,))
    out = []
    for r in f.itertuples():
        k, _ = kind_of(r.strategy, meta)
        out.append({"ts": int(r.ts), "asset": r.symbol.split("/")[0], "side": r.side, "price": r.price,
                    "strategy": NICE_NAMES.get(k, k), "reason": r.reason})
    return out


@app.get("/api/scoreboard")
def scoreboard_api(retired: bool = False):
    from tb.scoreboard import scoreboard
    sb = scoreboard(store, cfg, include_retired=retired)
    if sb.empty:
        return []
    sb = sb.astype(object).where(sb.notna(), None)
    meta = auto_meta()
    rows = sb.to_dict("records")
    for r in rows:
        k, _ = kind_of(r["name"], meta)
        r["description"] = DESCRIPTIONS.get(k, "")
    return rows


@app.get("/api/markets")
def markets():
    out = {"crypto": [], "stocks": []}
    for u in store.universe():
        c = store.candles(cfg["exchange"], u["symbol"], "1h", limit=25)
        px = price(u["symbol"], c.close.iloc[-1] if len(c) else None)
        out["crypto"].append({"symbol": u["symbol"], "name": u["symbol"].split("/")[0], "price": px,
                              "change": px / c.close.iloc[0] - 1 if px and len(c) >= 25 else None})
    if stocks.enabled():
        for s in stocks.symbols(cfg):
            c = store.candles(stocks.EXCHANGE, s, "1d", limit=2)
            if c.empty:
                continue
            px = price(s, c.close.iloc[-1])
            out["stocks"].append({"symbol": s, "name": s, "price": px,
                                  "change": px / c.close.iloc[-2] - 1 if len(c) >= 2 else None})
    return out


@app.get("/api/candles")
def candles(symbol: str):
    stock = stocks.is_stock(symbol)
    if stock:
        df = store.candles(stocks.EXCHANGE, symbol, "1d", limit=180)
    elif symbol in cfg["minute_symbols"]:
        df = store.candles(cfg["exchange"], symbol, "1m", limit=24 * 60)
        df = df.set_index(df.index.floor("15min")).groupby(level=0).agg(
            {"ts": "first", "open": "first", "high": "max", "low": "min", "close": "last"})
    else:
        df = store.candles(cfg["exchange"], symbol, "1h", limit=24 * 14)
    fills = store.query("SELECT ts, side, price FROM fills WHERE symbol=? ORDER BY ts", (symbol,))
    return {"bars": [{"time": int(r.ts) // 1000, "open": r.open, "high": r.high, "low": r.low, "close": r.close}
                     for r in df.itertuples()],
            "fills": [{"time": int(r.ts) // 1000, "side": r.side, "price": r.price} for r in fills.itertuples()],
            "daily": stock}


@app.get("/api/intel")
def intel():
    from tb.analyst import latest_review
    from tb.auditor import latest_audit
    from tb.intel import mood, news_feed, smart_money_table
    fng = store.metric("MARKET", "fng", now_ms() - 90 * 86_400_000)
    nf = news_feed(store, hours=72, limit=40)
    text, when = latest_review(cfg)
    try:
        from tb.regime import current
        regime = {"crypto": current(store, cfg, "crypto"), "stocks": current(store, cfg, "stocks")}
    except Exception:                                            # noqa: BLE001
        regime = {}
    return {"regime": regime, "mood": mood(store, cfg),
            "fng": [{"t": int(r.ts), "v": int(r.value)} for r in fng.itertuples()],
            "smart": smart_money_table(store, [u["symbol"] for u in store.universe()]),
            "news": [{"ts": int(r.ts), "source": r.source, "title": r.title, "link": r.link, "score": int(r.score),
                      "tags": [t for t in (r.tags or "").split(",") if t]} for r in nf.itertuples()],
            "audit": latest_audit(cfg), "analyst": {"text": text, "ts": when, "enabled": bool(os.environ.get("ANTHROPIC_API_KEY")),
                                                    "status": store.control("analyst_status", "idle")}}


@app.get("/api/risk")
def risk_view():
    from tb.correlation import correlation, themes
    from tb.events import upcoming
    up = upcoming(store, hours=24 * 10)
    held = store.query("SELECT symbol FROM portfolio WHERE qty > 0").symbol.tolist()
    groups = themes(store, cfg, held) if held else []
    return {"events": [{"ts": int(r.ts), "kind": r.kind, "symbol": r.symbol, "title": r.title, "detail": r.detail}
                       for r in up.itertuples()],
            "bets": [{"assets": [s.split("/")[0] for s in g], "n": len(g)} for g in groups],
            "max_correlated": cfg.get("correlation", {}).get("max_correlated", 2)}


@app.get("/api/lab")
def lab():
    out = {"status": store.control("lab_status", "idle")}
    for key, pattern in (("crypto", "lab_2*.json"), ("stocks", "lab_stocks_*.json")):
        files = sorted(glob.glob(os.path.join(cfg["reports_dir"], pattern)))
        if not files:
            out[key] = None
            continue
        rep = json.load(open(files[-1]))
        top = sorted(rep.get("results", []), key=lambda r: -r["out_of_sample"]["sharpe"])[:15]
        out[key] = {"ts": os.path.getmtime(files[-1]) * 1000, "tests": len(rep.get("results", [])),
                    "summary": rep.get("strategy_summary", []),
                    "top": [{"asset": r["symbol"].split("/")[0], "strategy": NICE_NAMES.get(r["strategy"], r["strategy"]),
                             "ret": r["out_of_sample"]["total_return"], "hold": r["out_of_sample"].get("buy_hold_return"),
                             "sharpe": r["out_of_sample"]["sharpe"], "dd": r["out_of_sample"]["max_drawdown"],
                             "trades": r["out_of_sample"]["trades"], "recent": r["holdout"]["total_return"],
                             "pass": r["verdict"]["promote_to_paper"] in (True, "True"),
                             "failed": [k for k, v in r["verdict"]["checks"].items() if v not in (True, "True")]}
                            for r in top]}
    return out


@app.get("/api/activity")
def activity(limit: int = 80):
    ev = store.query("SELECT ts, level, source, message FROM events WHERE level IN ('trade','risk','warn','error') "
                     "ORDER BY id DESC LIMIT ?", (limit,))
    return [{"ts": int(r.ts), "level": r.level, "source": r.source, "message": r.message} for r in ev.itertuples()]


@app.get("/api/report", response_class=PlainTextResponse)
def report(hours: int = 24):
    from tb.report import claude_report
    return claude_report(store, cfg, hours)


@app.post("/api/kill")
async def kill(req: Request):
    on = bool((await req.json()).get("on"))
    store.set_control("kill_switch", "1" if on else "0")
    store.event("risk", "app", "Kill switch " + ("ACTIVATED" if on else "released") + " from the app")
    return {"kill": on}


@app.post("/api/action/{name}")
def action(name: str):
    if name == "lab":
        store.set_control("lab_request", "1")
    elif name == "analyst":
        store.set_control("analyst_request", "1")
    elif name == "summary":
        from tb import alerts
        from tb.report import daily_summary
        return {"sent": alerts.send(daily_summary(store, cfg))}
    elif name == "publish":
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from tb.publish import publish_report
        day = datetime.now(ZoneInfo(cfg.get("alerts", {}).get("timezone", "UTC"))).strftime("%Y-%m-%d")
        return {"result": publish_report(store, cfg, day)}
    else:
        raise HTTPException(404)
    return {"ok": True}


# ------------------------------------------------------------------ static
@app.get("/")
def index():
    return FileResponse(os.path.join(HERE, "index.html"), headers={"Cache-Control": "no-cache"})


@app.get("/manifest.json")
def manifest():
    return JSONResponse({"name": "Tradebot", "short_name": "Tradebot", "start_url": "/", "display": "standalone",
                         "background_color": "#0b0f17", "theme_color": "#0b0f17",
                         "icons": [{"src": "/icon.png", "sizes": "512x512", "type": "image/png"}]})


@app.get("/icon.png")
def icon():
    return FileResponse(os.path.join(HERE, "icon.png"))

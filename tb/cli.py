"""Command line entry point.

  python -m tb.cli universe          refresh the coin list now
  python -m tb.cli backfill          download history into the database
  python -m tb.cli record            run the live recorder (forever)
  python -m tb.cli lab               run the Strategy Lab once (all coins)
  python -m tb.cli lab-service       rerun the Lab weekly / on request from the dashboard (forever)
  python -m tb.cli intel             run the intel team: mood, smart money, news, auditor, analyst (forever)
  python -m tb.cli audit             run the Performance Auditor once
  python -m tb.cli analyst           ask the Claude Research Analyst for a review now
  python -m tb.cli stocks-record     run the US stock recorder (forever; needs Alpaca keys)
  python -m tb.cli stock-lab         run the Strategy Lab on stocks once
  python -m tb.cli paper             run the live paper trader (forever)
  python -m tb.cli demo-data         fill the DB with synthetic prices (offline testing only)
"""
import argparse
import glob
import json
import os
import time

import numpy as np

from .config import TF_MS, load_config
from .storage import Store, now_ms


def demo_data(store, cfg, days=1095, seed=7, n_coins=6):
    """Synthetic regime-switching prices so everything can be tested without internet.
    Never use results from this data for decisions."""
    rng = np.random.default_rng(seed)
    syms = ["BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT", "DOGE/USDT", "ADA/USDT"][:n_coins]
    store.set_universe([{"symbol": s, "rank": i + 1, "quote_volume": 1e9 / (i + 1),
                         "slippage_bps": 5 * (1 if i < 5 else 2)} for i, s in enumerate(syms)])
    for k, sym in enumerate(syms):
        p0 = [60_000, 1_650, 150, 0.5, 0.1, 0.4][k]
        for tf in (["1m", "1h"] if sym in cfg["minute_symbols"] else ["1h"]):
            n = days * 24 if tf == "1h" else min(days, cfg["backfill_days_1m"]) * 1440
            step = TF_MS[tf]
            scale = np.sqrt(step / TF_MS["1h"])
            regime = np.repeat(rng.choice([-1, 0, 0, 1], size=n // 500 + 1), 500)[:n]
            r = rng.standard_t(4, n) * 0.006 * scale + regime * 0.0004 * scale ** 2
            close = p0 * np.exp(np.cumsum(r))
            open_ = np.r_[p0, close[:-1]]
            hi = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.002 * scale, n)))
            lo = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.002 * scale, n)))
            vol = rng.lognormal(3, 0.5, n) * (1 + 5 * np.abs(r) / (0.006 * scale))
            t0 = (now_ms() // step) * step - (n - 1) * step
            store.upsert_candles(cfg["exchange"], sym, tf,
                                 [(t0 + i * step, open_[i], hi[i], lo[i], close[i], vol[i]) for i in range(n)])
            store.set_ticker(cfg["exchange"], sym, float(close[-1]))
            if tf == "1h":   # fake funding every 8h
                fts = list(range(t0, t0 + n * step, 8 * 3_600_000))
                store.upsert_funding(cfg["exchange"], sym, [(t, rng.normal(0.00005, 0.0002)) for t in fts])
        print(f"[demo] {sym}")
    store.event("warn", "demo", "Database filled with SYNTHETIC demo data")


def demo_stocks(store, cfg, years=10, seed=3):
    """Synthetic daily stock prices for offline testing only."""
    from .stocks import EXCHANGE, symbols
    rng = np.random.default_rng(seed)
    n = years * 252
    day = 86_400_000
    t0 = (now_ms() // day) * day - (n + n // 2) * day
    ts = [t0 + int(i * 7 / 5) * day for i in range(n)]
    for sym in symbols(cfg):
        r = rng.normal(0.0004, 0.015, n)
        close = 100 * np.exp(np.cumsum(r))
        open_ = np.r_[100, close[:-1]] * (1 + rng.normal(0, 0.004, n))
        hi, lo = np.maximum(open_, close) * 1.006, np.minimum(open_, close) * 0.994
        store.upsert_candles(EXCHANGE, sym, "1d", [(ts[i], open_[i], hi[i], lo[i], close[i], 1e6) for i in range(n)])
        store.set_ticker(EXCHANGE, sym, float(close[-1]))
    print(f"[demo] {len(symbols(cfg))} synthetic stocks")


def lab_service(store, cfg):
    """Reruns the Lab every `lab.every_days`, or immediately when the dashboard's
    'Run Lab now' button is pressed. Runs at low CPU priority so live trading isn't slowed."""
    from .backtest import run_lab
    from .universe import active_symbols
    try:
        os.nice(10)
    except OSError:
        pass
    started = time.time()
    store.set_control("lab_status", "idle")
    while True:
        try:
            reports = sorted(glob.glob(f"{cfg['reports_dir']}/lab_2*.json"))
            age_days = (time.time() - os.path.getmtime(reports[-1])) / 86400 if reports else 1e9
            if reports and "strategy_summary" not in open(reports[-1]).read(2_000_000):
                age_days = 1e9          # old single-coin report -> run the multi-coin Lab now
            requested = store.control("lab_request", "0") == "1"
            uni = store.universe()
            syms = [u["symbol"] for u in uni] or active_symbols(store, cfg)
            ready = sum((store.last_candle_ts(cfg["exchange"], s, "1h") or 0) > now_ms() - 3 * 3_600_000 for s in syms)
            # wait for the coin list AND its price history before testing (fallback after 6h)
            fng_ok = not store.metric("MARKET", "fng").empty or time.time() - started > 1800
            data_ok = (bool(uni) and ready >= 0.8 * len(syms) and fng_ok) or time.time() - started > 6 * 3600
            # last run didn't cover the current coin list -> retest
            if reports and uni and data_ok:
                try:
                    last = json.load(open(reports[-1]))
                    covered = ({r["symbol"] for r in last.get("results", [])} | set(last.get("skipped_not_enough_history", []))
                               | set(last.get("symbols_attempted", [])))
                    from .strategies import PARAM_GRID
                    gap = not set(syms) <= covered or not set(PARAM_GRID) <= set(last.get("strategies_tested", []))
                    if gap and time.time() - os.path.getmtime(reports[-1]) > 6 * 3600:   # at most every 6h
                        age_days = 1e9
                    if last.get("profit_rules") != (cfg.get("profit") or {}):   # profit-taking rules changed -> retest now
                        age_days = 1e9
                        store.set_control("stock_lab_request", "1")
                except (json.JSONDecodeError, OSError):
                    age_days = 1e9
            if requested or (age_days >= cfg["lab"]["every_days"] and data_ok):
                store.set_control("lab_request", "0")
                store.set_control("lab_status", "running: starting")
                store.event("info", "lab", "Strategy Lab run started" + (" (requested from dashboard)" if requested else " (weekly)"))
                run_lab(store, cfg, progress=lab_progress(store, "running: "))
                store.set_control("lab_status", "idle")
                if requested:
                    store.set_control("stock_lab_request", "1")     # "Run Lab now" also reruns stocks
                if cfg.get("analyst", {}).get("enabled", True) and not requested:
                    store.set_control("analyst_request", "1")      # weekly review right after the weekly Lab
            maybe_stock_lab(store, cfg, run_lab)
        except Exception as e:
            store.event("error", "lab", f"{type(e).__name__}: {e}"[:500])
            store.set_control("lab_status", "idle")
        store.heartbeat("lab")
        time.sleep(60)


def lab_progress(store, prefix):
    """Progress callback that also keeps the lab's heartbeat fresh during long runs,
    so the app doesn't flag a busy lab as 'not responding'."""
    def cb(m):
        store.set_control("lab_status", prefix + m.replace("[lab] ", ""))
        store.heartbeat("lab")
    return cb


def maybe_stock_lab(store, cfg, run_lab):
    """Stock Lab: first run once ~3 years of daily history is in, then weekly (or on request)."""
    from . import stocks
    if not stocks.enabled() or not stocks.symbols(cfg):
        return
    reports = sorted(glob.glob(f"{cfg['reports_dir']}/lab_stocks_*.json"))
    age_days = (time.time() - os.path.getmtime(reports[-1])) / 86400 if reports else 1e9
    requested = store.control("stock_lab_request", "0") == "1"
    # stock list grew (e.g. the wider Dec 2026 list): retest once the new stocks' history is in (max every 6h)
    if reports and age_days * 24 >= 6:
        try:
            last = set(json.load(open(reports[-1])).get("symbols_attempted", []))
            new = [x for x in stocks.symbols(cfg) if x not in last]
            have = store.query("SELECT symbol, COUNT(*) n FROM candles WHERE exchange='alpaca' AND timeframe='1d' "
                               "GROUP BY symbol")
            ready = set(have[have.n >= cfg.get("stocks", {}).get("min_bars", 900)].symbol)
            if new and sum(x in ready for x in new) >= 0.8 * len(new):
                requested = True
        except (json.JSONDecodeError, OSError):
            pass
    spy = store.query("SELECT COUNT(*) n FROM candles WHERE exchange='alpaca' AND symbol='SPY' AND timeframe='1d'").n[0]
    if (requested or age_days >= cfg["lab"]["every_days"]) and spy >= 750:
        store.set_control("stock_lab_request", "0")
        store.event("info", "lab", "Stock Lab run started")
        run_lab(store, cfg, market="stocks",
                progress=lab_progress(store, "running (stocks): "))
        store.set_control("lab_status", "idle")
    maybe_hourly_stock_lab(store, cfg, run_lab)


def maybe_hourly_stock_lab(store, cfg, run_lab):
    """Hourly stock Lab: once enough hourly history is in, then weekly (or with the daily stock Lab request)."""
    from . import stocks
    if not stocks.enabled() or not stocks.hourly_symbols(cfg):
        return
    h = cfg["stocks"].get("hourly") or {}
    reports = sorted(glob.glob(f"{cfg['reports_dir']}/lab_stockshourly_*.json"))
    age_days = (time.time() - os.path.getmtime(reports[-1])) / 86400 if reports else 1e9
    spy = store.query("SELECT COUNT(*) n FROM candles WHERE exchange='alpaca' AND symbol='SPY' AND timeframe='1h'").n[0]
    requested = store.control("hourly_lab_request", "0") == "1"
    if (age_days >= cfg["lab"]["every_days"] or requested) and spy >= h.get("min_bars", 3000):
        store.set_control("hourly_lab_request", "0")
        store.event("info", "lab", "Hourly stock Lab run started")
        run_lab(store, cfg, market="stocks_1h", progress=lab_progress(store, "running (hourly stocks): "))
        store.set_control("lab_status", "idle")


def intel_service(store, cfg):
    """Market Mood Watcher, Smart Money Tracker, News & Gov Watcher, Performance Auditor and
    Claude Research Analyst, all on their own schedules."""
    from .analyst import run_analyst
    from .auditor import maybe_audit
    from .events import update_earnings, update_macro
    from .intel import rescore_all, update_fear_greed, update_news, update_smart_money
    from . import stocks as _stocks
    from .market import make_exchange
    from .universe import active_symbols
    icfg = cfg.get("intel", {})
    fex = make_exchange(cfg, futures=True)
    perps = set()
    last = {"news": 0, "fng": 0, "smart": 0, "macro": 0, "earnings": 0}
    store.set_control("analyst_status", "idle")
    try:
        rescore_all(store)
    except Exception as e:
        store.event("warn", "intel", f"rescore: {e}"[:200])
    while True:
        t = time.time()
        jobs = [("news", 600, lambda: update_news(store, cfg)),
                ("macro", 6 * 3600, lambda: update_macro(store, cfg)),
                ("fng", 3600, lambda: update_fear_greed(store))]
        if icfg.get("smart_money", True):
            def smart():
                if not perps:
                    fex.load_markets()
                    perps.update(m.split(":")[0] for m in fex.markets if m.endswith(":USDT"))
                coins = [s for s in active_symbols(store, cfg) if s in perps][: icfg.get("smart_money_coins", 12)]
                update_smart_money(store, cfg, fex, coins)
            jobs.append(("smart", 900, smart))
        if _stocks.enabled():
            jobs.append(("earnings", 12 * 3600, lambda: update_earnings(store, cfg)))
        for name, every, fn in jobs:
            if t - last[name] >= every:
                last[name] = t
                try:
                    fn()
                except Exception as e:
                    store.event("warn", "intel", f"{name}: {type(e).__name__}: {e}"[:300])
        try:
            maybe_audit(store, cfg)
        except Exception as e:
            store.event("error", "auditor", f"{type(e).__name__}: {e}"[:300])
        try:
            from .research import maybe_research
            maybe_research(store, cfg)
        except Exception as e:
            store.event("error", "research", f"{type(e).__name__}: {e}"[:300])
        if store.control("analyst_request", "0") == "1" and not store.control("lab_status", "idle").startswith("running"):
            store.set_control("analyst_request", "0")
            store.set_control("analyst_status", "writing")
            try:
                run_analyst(store, cfg)
            except Exception as e:
                store.event("error", "analyst", f"{type(e).__name__}: {e}"[:300])
            store.set_control("analyst_status", "idle")
        store.heartbeat("intel")
        time.sleep(30)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["universe", "backfill", "record", "stocks-record", "lab", "stock-lab", "lab-service", "intel", "audit",
                                    "analyst", "paper", "demo-data", "demo-stocks", "telegram", "research"])
    ap.add_argument("--config")
    ap.add_argument("--symbols", nargs="*")
    ap.add_argument("--strategies", nargs="*")
    a = ap.parse_args()
    cfg = load_config(a.config)
    store = Store(cfg["db_path"])

    if a.cmd == "universe":
        from .market import make_exchange
        from .universe import refresh_universe
        for r in refresh_universe(store, cfg, make_exchange(cfg)):
            print(r["rank"], r["symbol"], f"${r['quote_volume']:,.0f}", f"{r['slippage_bps']}bps")
    elif a.cmd == "backfill":
        from .market import backfill
        backfill(store, cfg, symbols=a.symbols)
    elif a.cmd == "record":
        from .market import record_forever
        record_forever(store, cfg)
    elif a.cmd == "lab":
        from .backtest import run_lab
        path, _ = run_lab(store, cfg, a.symbols, a.strategies)
        print(f"Report saved: {path}")
    elif a.cmd == "stocks-record":
        from .stocks import record_stocks_forever
        record_stocks_forever(store, cfg)
    elif a.cmd == "stock-lab":
        from .backtest import run_lab
        print(run_lab(store, cfg, a.symbols, a.strategies, market="stocks")[0])
    elif a.cmd == "demo-stocks":
        demo_stocks(store, cfg)
    elif a.cmd == "lab-service":
        lab_service(store, cfg)
    elif a.cmd == "intel":
        intel_service(store, cfg)
    elif a.cmd == "audit":
        from .auditor import audit
        print(json.dumps(audit(store, cfg), indent=1, default=str))
    elif a.cmd == "analyst":
        from .analyst import run_analyst
        print(run_analyst(store, cfg))
    elif a.cmd == "paper":
        from .paper import PaperTrader
        PaperTrader(store, cfg).run_forever()
    elif a.cmd == "demo-data":
        demo_data(store, cfg)
    elif a.cmd == "telegram":
        from .telegram_bot import poll_forever
        poll_forever(store, cfg)
    elif a.cmd == "research":
        from .research import run_research
        print(json.dumps(run_research(store, cfg), indent=1, default=str))


if __name__ == "__main__":
    main()

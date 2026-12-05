"""Command line entry point.

  python -m tb.cli universe          refresh the coin list now
  python -m tb.cli backfill          download history into the database
  python -m tb.cli record            run the live recorder (forever)
  python -m tb.cli lab               run the Strategy Lab once (all coins)
  python -m tb.cli lab-service       rerun the Lab weekly / on request from the dashboard (forever)
  python -m tb.cli intel             run the intel team: mood, smart money, news, auditor, analyst (forever)
  python -m tb.cli audit             run the Performance Auditor once
  python -m tb.cli analyst           ask the Claude Research Analyst for a review now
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
            reports = sorted(glob.glob(f"{cfg['reports_dir']}/lab_*.json"))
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
                    from .strategies import REGISTRY
                    gap = not set(syms) <= covered or not set(REGISTRY) <= set(last.get("strategies_tested", []))
                    if gap and time.time() - os.path.getmtime(reports[-1]) > 6 * 3600:   # at most every 6h
                        age_days = 1e9
                except (json.JSONDecodeError, OSError):
                    age_days = 1e9
            if requested or (age_days >= cfg["lab"]["every_days"] and data_ok):
                store.set_control("lab_request", "0")
                store.set_control("lab_status", "running: starting")
                store.event("info", "lab", "Strategy Lab run started" + (" (requested from dashboard)" if requested else " (weekly)"))
                run_lab(store, cfg, progress=lambda m: store.set_control("lab_status", "running: " + m.replace("[lab] ", "")))
                store.set_control("lab_status", "idle")
                if cfg.get("analyst", {}).get("enabled", True) and not requested:
                    store.set_control("analyst_request", "1")      # weekly review right after the weekly Lab
        except Exception as e:
            store.event("error", "lab", f"{type(e).__name__}: {e}"[:500])
            store.set_control("lab_status", "idle")
        store.heartbeat("lab")
        time.sleep(60)


def intel_service(store, cfg):
    """Market Mood Watcher, Smart Money Tracker, News & Gov Watcher, Performance Auditor and
    Claude Research Analyst, all on their own schedules."""
    from .analyst import run_analyst
    from .auditor import maybe_audit
    from .intel import rescore_all, update_fear_greed, update_news, update_smart_money
    from .market import make_exchange
    from .universe import active_symbols
    icfg = cfg.get("intel", {})
    fex = make_exchange(cfg, futures=True)
    perps = set()
    last = {"news": 0, "fng": 0, "smart": 0}
    store.set_control("analyst_status", "idle")
    try:
        rescore_all(store)
    except Exception as e:
        store.event("warn", "intel", f"rescore: {e}"[:200])
    while True:
        t = time.time()
        jobs = [("news", 600, lambda: update_news(store, cfg)),
                ("fng", 3600, lambda: update_fear_greed(store))]
        if icfg.get("smart_money", True):
            def smart():
                if not perps:
                    fex.load_markets()
                    perps.update(m.split(":")[0] for m in fex.markets if m.endswith(":USDT"))
                coins = [s for s in active_symbols(store, cfg) if s in perps][: icfg.get("smart_money_coins", 12)]
                update_smart_money(store, cfg, fex, coins)
            jobs.append(("smart", 900, smart))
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
    ap.add_argument("cmd", choices=["universe", "backfill", "record", "lab", "lab-service", "intel", "audit", "analyst", "paper", "demo-data"])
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


if __name__ == "__main__":
    main()

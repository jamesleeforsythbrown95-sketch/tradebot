"""Command line entry point.

  python -m tb.cli backfill          download history into the database
  python -m tb.cli record            run the live recorder (forever)
  python -m tb.cli lab               run the Strategy Lab (walk-forward + holdout)
  python -m tb.cli paper             run the live paper trader (forever)
  python -m tb.cli demo-data         fill the DB with synthetic prices (offline testing only)
"""
import argparse

import numpy as np

from .config import TF_MS, load_config
from .storage import Store, now_ms


def demo_data(store, cfg, days=1095, seed=7):
    """Synthetic regime-switching prices so everything can be tested without internet.
    Never use results from this data for decisions."""
    rng = np.random.default_rng(seed)
    for sym, p0 in zip(cfg["symbols"], [60_000, 1_650, 150, 0.5]):
        for tf in cfg["timeframes"]:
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
            rows = [(t0 + i * step, open_[i], hi[i], lo[i], close[i], vol[i]) for i in range(n)]
            store.upsert_candles(cfg["exchange"], sym, tf, rows)
            store.set_ticker(cfg["exchange"], sym, float(close[-1]))
            print(f"[demo] {sym} {tf}: {n} synthetic candles")
    store.event("warn", "demo", "Database filled with SYNTHETIC demo data")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["backfill", "record", "lab", "paper", "demo-data"])
    ap.add_argument("--config")
    ap.add_argument("--symbols", nargs="*")
    ap.add_argument("--strategies", nargs="*")
    a = ap.parse_args()
    cfg = load_config(a.config)
    store = Store(cfg["db_path"])

    if a.cmd == "backfill":
        from .market import backfill
        backfill(store, cfg, symbols=a.symbols)
    elif a.cmd == "record":
        from .market import record_forever
        record_forever(store, cfg)
    elif a.cmd == "lab":
        from .backtest import run_lab
        path, _ = run_lab(store, cfg, a.symbols, a.strategies)
        print(f"Report saved: {path}")
    elif a.cmd == "paper":
        from .paper import PaperTrader
        PaperTrader(store, cfg).run_forever()
    elif a.cmd == "demo-data":
        demo_data(store, cfg)


if __name__ == "__main__":
    main()

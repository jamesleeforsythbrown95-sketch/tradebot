"""Hourly stock strategies: regular-hours filter, no peeking at today's daily close, Lab run + naming."""
import numpy as np
import pandas as pd

from tb import stocks


def _bars(day, hours):
    return [{"t": pd.Timestamp(f"{day} {h:02d}:00", tz="America/New_York").tz_convert("UTC").isoformat()} for h in hours]


def test_regular_hours_only():
    kept = stocks._regular_hours(_bars("2026-12-07", range(4, 20)))      # Monday 4am-7pm ET
    hours = [pd.Timestamp(b["t"]).tz_convert("America/New_York").hour for b in kept]
    assert hours == list(range(9, 16))
    assert stocks._regular_hours(_bars("2026-12-12", range(9, 16))) == []  # Saturday


def _seed(store, syms=("SPY", "QQQ"), days=900):
    rng = np.random.default_rng(3)
    d0 = pd.Timestamp("2023-06-01", tz="UTC")
    for k, s in enumerate(syms):
        px = 100 * np.exp(np.cumsum(rng.normal(0.0004, 0.01, days)))
        drows, hrows = [], []
        for i in range(days):
            day = d0 + pd.Timedelta(days=i)
            if day.weekday() >= 5:
                continue
            ts = int(day.timestamp() * 1000)
            drows.append((ts, px[i], px[i] * 1.01, px[i] * 0.99, px[i], 1e6))
            for h in range(7):
                p = px[i] * (1 + rng.normal(0, 0.003))
                hrows.append((ts + (14 + h) * 3_600_000, p, p * 1.002, p * 0.998, p, 1e5))
        store.upsert_candles("alpaca", s, "1d", drows)
        store.upsert_candles("alpaca", s, "1h", hrows)


def test_hourly_features_use_yesterdays_daily_values(cfg, store):
    cfg["stocks"]["symbols"] = ["SPY", "QQQ"]
    _seed(store)
    h = stocks.load_stock(store, cfg, "QQQ", tf="1h")
    d = stocks.load_stock(store, cfg, "QQQ", tf="1d")
    assert {"mkt_up", "rs_63"} <= set(h.columns)
    # an hourly bar on day D carries day D-1's daily rank, never day D's
    day = d.index[300]
    prev = d.index[d.index.get_loc(day) - 1]
    hr = h[(h.index >= day) & (h.index < day + pd.Timedelta(days=1))]
    assert (hr["rs_63"] == d.loc[prev, "rs_63"]).all() or np.isnan(d.loc[prev, "rs_63"])


def test_hourly_lab_runs_and_names(cfg, store, monkeypatch):
    import json
    import os
    from tb.backtest import run_lab
    cfg["stocks"]["symbols"] = ["SPY", "QQQ"]
    cfg["stocks"]["hourly"]["symbols"] = ["SPY", "QQQ"]
    _seed(store)
    path, results = run_lab(store, cfg, market="stocks_1h", strategies=["breakout"])
    assert "lab_stockshourly_" in path and results
    assert all(r["timeframe"] == "1h" for r in results)
    assert os.path.exists(os.path.join(cfg["reports_dir"], "paper_auto_stocks_1h.json"))
    from tb.backtest import choose_paper
    r = dict(results[0]); r["verdict"] = {**r["verdict"], "promote_to_paper": True}
    assert choose_paper([r], cfg)[0]["name"].endswith("_1h")

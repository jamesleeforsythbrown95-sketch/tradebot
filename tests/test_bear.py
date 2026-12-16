"""Bear-market toolkit: market-condition labels, the safe-haven strategy, inverse ETFs, Lab results by condition."""
import numpy as np
import pandas as pd

from conftest import make_df
from tb import regime as RG
from tb.strategies import make_target


def test_regime_labels():
    up = pd.Series(np.linspace(100, 200, 400), index=pd.date_range("2020-01-01", periods=400, freq="D", tz="UTC"))
    down = pd.Series(np.linspace(200, 100, 400), index=up.index)
    assert RG.regime_series(up).iloc[-1] == "bull"
    assert RG.regime_series(down).iloc[-1] == "bear"
    assert RG.regime_series(up).iloc[0] == ""
    lab = RG.regime_series(down)
    assert RG.label_at(lab, "2021-01-30") == "bear"
    assert RG.label_at(lab, int(pd.Timestamp("2021-01-30", tz="UTC").timestamp() * 1000)) == "bear"
    g = RG.by_regime([{"entry_time": "2021-01-30", "pnl_pct": 0.02}, {"entry_time": "2021-01-31", "pnl_pct": -0.01}], lab)
    assert g["bear"]["trades"] == 2 and g["bear"]["win_rate"] == 0.5


def test_safe_haven_only_in_bear_markets():
    df = make_df(np.linspace(100, 130, 300), freq="D")
    df["rs_63"] = 3.0                                   # among the strongest
    df["mkt_up"] = 1.0
    df.loc[df.index[150:250], "mkt_up"] = 0.0           # market in a downtrend for 100 days
    t = make_target("safe_haven", df, {"lookback": 63, "top_k": 10, "trend_len": 20})
    assert t.iloc[:150].sum() == 0                      # never in a bull market
    assert t.iloc[160:240].min() == 1                   # sheltering during the downtrend
    assert t.iloc[260:].sum() == 0                      # out once the market recovers


def test_inverse_etf_not_blocked_by_spy_guard(cfg, store, monkeypatch):
    from tb import paper
    pt = paper.PaperTrader(store, cfg)
    monkeypatch.setattr(pt, "_price", lambda sym, fb=0: 90.0)       # SPY "down 10% today"
    monkeypatch.setattr(pt.store, "candles", lambda *a, **k: pd.DataFrame({"close": [100.0, 100.0]}))
    monkeypatch.setattr(paper.events, "entry_block", lambda *a, **k: None)
    assert "crash guard" in (pt._portfolio_veto("x_qqq", "QQQ", 0) or "")
    assert pt._portfolio_veto("x_sh", "SH", 0) is None


def test_lab_reports_bear_results(cfg, store):
    from tb import cli
    from tb.backtest import run_lab
    import json
    cfg["lab"]["min_bars"] = 500
    cli.demo_data(store, cfg, days=700, n_coins=1)
    path, results = run_lab(store, cfg, strategies=["breakout"])
    assert results and "by_regime" in results[0]
    assert set(results[0]["by_regime"]) <= {"bull", "bear", "sideways", "unknown"}


def test_trips_by_regime_handles_unlabelled_old_trades():
    from tb.trades import trips_by_regime
    f = pd.DataFrame([dict(side="buy", qty=1, price=100, fee=0, regime=np.nan),
                      dict(side="sell", qty=1, price=110, fee=0, regime=None),
                      dict(side="buy", qty=1, price=100, fee=0, regime="bear"),
                      dict(side="sell", qty=1, price=90, fee=0, regime=None)])
    out = trips_by_regime(f)
    assert set(out) == {"unknown", "bear"}
    sorted(out.items())                                   # mixed labels must sort (was a TypeError)

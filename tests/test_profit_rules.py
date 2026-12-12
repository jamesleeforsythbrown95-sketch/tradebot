"""Profit-taking rules: break-even at +3%, half sold at +8%, trailing stop from +5% (same in Lab and live)."""
import numpy as np
import pandas as pd

from conftest import make_df
from tb import risk as R
from tb.backtest import simulate


def test_modes(cfg):
    assert R.profit_rules(cfg)["fraction"] == 0.5
    assert R.profit_rules(cfg, {"profit_mode": "full"})["fraction"] == 1.0
    assert R.profit_rules(cfg, {"profit_mode": "run"})["fraction"] == 0.0
    assert R.profit_rules(cfg, {"profit_exits": False}) == {}


def test_stop_stages(cfg):
    pr = R.profit_rules(cfg)
    # stage 1: nothing changes below +3%
    assert R.profit_stop(100, 102, 95, 0.5, pr) == 95
    # stage 2: break-even at +3%
    assert 100 <= R.profit_stop(100, 103.5, 95, 0.5, pr, fee=0.001) < 101
    # stage 3: trailing from +5%: at least 3% under the best price
    assert abs(R.profit_stop(100, 110, 95, 0.5, pr) - 110 * 0.97) < 1e-9
    # jumpy coin: ATR-based gap is bigger than 3%
    assert R.profit_stop(100, 110, 95, 3.0, pr) < 110 * 0.97
    # never moves down
    assert R.profit_stop(100, 104, 106, 0.5, pr) == 106


def test_backtest_banks_profit_on_spike_then_crash(cfg):
    path = np.concatenate([np.full(50, 100.), np.linspace(100, 112, 60), np.linspace(112, 95, 80), np.full(110, 95.)])
    df = make_df(path)
    tgt = pd.Series(0, index=df.index); tgt.iloc[49:250] = 1
    _, trades, _ = simulate(df, tgt, cfg)
    assert len(trades) == 1, "half + rest must count as ONE trade"
    assert trades[0]["pnl_pct"] > 0.06 and trades[0]["partial_taken"]
    _, hold, _ = simulate(df, tgt, cfg, params={"profit_exits": False})
    assert sum(t["pnl_pct"] for t in hold) < trades[0]["pnl_pct"]


def test_backtest_no_reentry_on_same_signal_after_profit(cfg):
    path = np.concatenate([np.full(50, 100.), np.linspace(100, 115, 40), np.linspace(115, 104, 40), np.full(170, 104.)])
    df = make_df(path)
    tgt = pd.Series(0, index=df.index); tgt.iloc[49:299] = 1
    cfg["profit"]["mode"] = "full"
    _, trades, _ = simulate(df, tgt, cfg)
    assert len(trades) == 1 and trades[0]["reason"] == "take_profit"

"""Trade counting with partial sells, and the retirement buffer."""
import pandas as pd

from tb.backtest import choose_paper
from tb.trades import round_trips


def test_round_trips_partial_counts_once():
    f = pd.DataFrame([dict(side="buy", qty=1, price=100, fee=0.1), dict(side="sell", qty=.5, price=108, fee=0.05),
                      dict(side="sell", qty=.5, price=116, fee=0.06), dict(side="buy", qty=2, price=50, fee=0.1),
                      dict(side="sell", qty=2, price=48, fee=0.1), dict(side="buy", qty=1, price=10, fee=0)])
    r = round_trips(f)
    assert len(r) == 2 and abs(r[0] - 0.1178) < 1e-3 and r[1] < 0


def _res(sym, strat, sharpe, hold, fails):
    checks = {k: True for k in ["oos_sharpe_above_0.5", "oos_profit_factor_above_1.2", "oos_drawdown_under_25pct",
                                "majority_windows_profitable", "enough_trades", "holdout_positive", "holdout_not_halted"]}
    for c in fails:
        checks[c] = False
    return {"symbol": sym, "strategy": strat, "timeframe": "1d", "recommended_params": {},
            "out_of_sample": {"sharpe": sharpe, "total_return": .1, "max_drawdown": -.05, "trades": 40},
            "holdout": {"total_return": hold, "halted": False}, "windows": [1] * 8,
            "verdict": {"promote_to_paper": not fails, "checks": checks}, "gates_failed": len(fails)}


def test_retirement_buffer(cfg):
    prev = [{"name": "ma_cross_cost", "strikes": 0}, {"name": "breakout_eth", "strikes": 0},
            {"name": "ma_cross_spy", "strikes": 0}, {"name": "ma_cross_wmt", "strikes": 1}]
    out = {e["name"]: e for e in choose_paper([
        _res("COST", "ma_cross", 1.0, -0.005, ["holdout_positive"]),                       # near miss -> watch
        _res("ETH/USDT", "breakout", 1.2, -0.01, ["majority_windows_profitable", "holdout_positive", "enough_trades"]),
        _res("SPY", "ma_cross", 0.9, -0.05, ["holdout_positive"]),                          # -5% recent -> retire
        _res("WMT", "ma_cross", 0.2, 0.01, ["oos_sharpe_above_0.5"]),                       # 2nd miss -> retire
        _res("QQQ", "mean_reversion", 1.2, 0.01, [])], cfg, prev)}
    assert out["mean_reversion_qqq"]["status"] == "promoted"
    assert out["ma_cross_cost"]["status"] == "watch" and out["ma_cross_cost"]["strikes"] == 1
    for gone in ("breakout_eth", "ma_cross_spy", "ma_cross_wmt"):
        assert gone not in out

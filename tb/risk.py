"""Risk Manager: hard rules with veto power. Used identically by the backtester
and the paper trader. The research/learning loop must never modify this file
or the `risk:` block of config.yaml."""
import math


def position_size(equity: float, price: float, atr_value: float, risk: dict) -> tuple[float, float]:
    """Return (qty, stop_price). Sized so hitting the stop loses ~risk_per_trade of equity,
    capped at max_position_pct of equity."""
    if not (equity > 0 and price > 0 and atr_value and math.isfinite(atr_value) and atr_value > 0):
        return 0.0, 0.0
    stop_dist = risk["stop_atr_mult"] * atr_value
    qty = equity * risk["risk_per_trade"] / stop_dist
    qty = min(qty, equity * risk["max_position_pct"] / price)
    return qty, price - stop_dist


def drawdown_breached(equity: float, peak: float, risk: dict) -> bool:
    return peak > 0 and equity < peak * (1 - risk["max_drawdown"])


def daily_loss_breached(equity: float, day_start: float, risk: dict) -> bool:
    return day_start > 0 and equity < day_start * (1 - risk["daily_loss_limit"])


def buy_fill(price: float, costs: dict) -> float:
    return price * (1 + costs["slippage_bps"] / 10_000)


def sell_fill(price: float, costs: dict) -> float:
    return price * (1 - costs["slippage_bps"] / 10_000)



PROFIT_MODES = {"half": 0.5, "full": 1.0, "run": 0.0}   # share of the position sold at the take-profit target


def profit_rules(cfg: dict, params: dict | None = None) -> dict:
    """Profit-taking settings for one strategy.
    Base settings come from config `profit:`. The Lab may pick a mode per strategy
    (params["profit_mode"]: half | full | run). params {"profit_exits": false} switches it all off
    (used for 'hold' comparison experiments)."""
    params = params or {}
    if params.get("profit_exits") is False:
        return {}
    pr = dict(cfg.get("profit") or {})
    if not pr:
        return {}
    mode = params.get("profit_mode") or pr.get("mode", "half")
    pr["mode"] = mode
    pr["fraction"] = PROFIT_MODES.get(mode, 0.5) if pr.get("take_profit") else 0.0
    return pr


def profit_stop(entry: float, best: float, stop: float, atr_value: float, pr: dict, fee: float = 0.0) -> float:
    """Where the stop should be now, given the best price since entry. Never moves down.
    Stage 1: normal safety stop.
    Stage 2 (best >= +breakeven_at): stop moves to break-even (entry + fees): the trade can't lose.
    Stage 3 (best >= +trail_after): trailing stop below the best price; the gap is the larger of
             trail_pct and trail_atr_mult x ATR (so jumpy coins get more room)."""
    if not pr or entry <= 0 or best <= 0:
        return stop
    be = pr.get("breakeven_at")
    if be and best >= entry * (1 + be):
        stop = max(stop, entry * (1 + 2 * fee))
    arm = pr.get("trail_after")
    if arm and best >= entry * (1 + arm):
        gap = max(pr.get("trail_pct") or 0.0, (pr.get("trail_atr_mult") or 0.0) * (atr_value or 0.0) / best)
        if gap > 0:
            stop = max(stop, best * (1 - gap))
    return stop

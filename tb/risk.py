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


def profit_rules(cfg: dict, params: dict | None = None) -> dict:
    """Profit-taking settings for a strategy: config `profit:` block, unless the strategy
    opts out with params {"profit_exits": false} (used for 'hold' comparison experiments)."""
    if params and params.get("profit_exits") is False:
        return {}
    return cfg.get("profit") or {}


def profit_exit(entry: float, high: float, price: float, stop: float, pr: dict):
    """Lock in wins. Returns (reason or None, new_stop).
    - take_profit: sell everything once price is take_profit above entry (e.g. +8%).
    - trailing: once the best price since entry is trail_after above entry, the stop follows
      trail_pct below that best price (never moves down)."""
    if not pr or entry <= 0:
        return None, stop
    tp = pr.get("take_profit")
    if tp and price >= entry * (1 + tp):
        return f"🎯 take-profit: up {price / entry - 1:+.1%} (target +{tp:.0%})", stop
    arm, trail = pr.get("trail_after"), pr.get("trail_pct")
    if arm and trail and high >= entry * (1 + arm):
        stop = max(stop, high * (1 - trail))
        if price <= stop:
            return f"🔒 trailing stop: fell {trail:.0%} from its best ({high:.6g}), locked in {price / entry - 1:+.1%}", stop
    return None, stop

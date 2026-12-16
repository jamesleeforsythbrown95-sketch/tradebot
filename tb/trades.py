"""Turn fills into round-trip trades. A position can be sold in parts (profit-taking sells half at the
target, the rest later), so a trade = one buy plus every sell until the position is empty."""


def round_trips(fills) -> list[float]:
    return [r for r, _ in round_trips_detailed(fills)]


def round_trips_detailed(fills) -> list[tuple[float, int]]:
    """Return (return after fees, exit time) for CLOSED trades, oldest first.
    `fills`: rows with side, qty, price and (optionally) fee, in time order, for ONE strategy."""
    rets, cost, proceeds, open_qty = [], 0.0, 0.0, 0.0
    has_fee = "fee" in getattr(fills, "columns", [])
    for r in fills.itertuples():
        fee = float(r.fee) if has_fee and r.fee == r.fee else 0.0
        q = float(r.qty or 0)
        if r.side == "buy":
            if open_qty > 1e-12 and cost:           # shouldn't happen (one position at a time); close it out
                rets.append((proceeds / cost - 1, int(getattr(r, "ts", 0) or 0)))
            cost, proceeds, open_qty = q * r.price + fee, 0.0, q
        elif open_qty > 1e-12:
            proceeds += q * r.price - fee
            open_qty -= q
            if open_qty <= max(1e-9, 1e-6 * q):     # fully sold -> trade complete
                rets.append((proceeds / cost - 1 if cost else 0.0, int(getattr(r, "ts", 0) or 0)))
                cost, proceeds, open_qty = 0.0, 0.0, 0.0
    return rets


def trips_by_regime(fills) -> dict:
    """Finished trades grouped by the market condition (regime) recorded on their buy."""
    out, reg, cost, proceeds, open_qty = {}, "", 0.0, 0.0, 0.0
    for r in fills.itertuples():
        fee = float(getattr(r, "fee", 0) or 0)
        q = float(r.qty or 0)
        if r.side == "buy":
            g = getattr(r, "regime", "")
            reg = g if isinstance(g, str) and g else "unknown"       # old trades have no label (NULL -> NaN)
            cost, proceeds, open_qty = q * r.price + fee, 0.0, q
        elif open_qty > 1e-12:
            proceeds += q * r.price - fee
            open_qty -= q
            if open_qty <= max(1e-9, 1e-6 * q):
                out.setdefault(reg, []).append(proceeds / cost - 1 if cost else 0.0)
                open_qty = 0.0
    return out

"""Lane history: which lane each strategy was in, and when.

Lanes: promoted ("passed every Lab test"), watch, probation, experimental, pinned.
Each stretch of time in one lane is a SEGMENT with the strategy's balance at its start and end.

The "passed strategies" result = for every promoted segment, the balance change during it.
When a strategy leaves the passed lane (or is retired), its result from that stretch is LOCKED IN:
it stays in the total forever, wins and losses alike. Nothing is deleted or refunded."""
import numpy as np
import pandas as pd

from .storage import Store, now_ms

PASSED = "promoted"

SCHEMA = """CREATE TABLE IF NOT EXISTS lane_segments(
  id INTEGER PRIMARY KEY, strategy TEXT, lane TEXT, start_ts INTEGER, start_eq REAL, end_ts INTEGER, end_eq REAL,
  peak_gain REAL DEFAULT 0, n_trades INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS idx_lane_segments_strategy ON lane_segments(strategy, end_ts);"""

_ready = set()


def _ensure(store: Store):
    if store.path in _ready:
        return
    with store.conn() as c:
        c.executescript(SCHEMA)
    _ready.add(store.path)


class LaneTracker:
    """Used by the paper trader. Keeps the open lane per strategy in memory; writes only on change."""

    def __init__(self, store: Store):
        self.store = store
        _ensure(store)
        rows = store.query("SELECT strategy, lane FROM lane_segments WHERE end_ts IS NULL")
        self.open = dict(zip(rows.strategy, rows.lane))

    def update(self, name: str, lane: str, equity: float, ts: int | None = None):
        if self.open.get(name) == lane:
            return
        ts = ts or now_ms()
        with self.store.conn() as c:
            if name in self.open:
                c.execute("UPDATE lane_segments SET end_ts=?, end_eq=? WHERE strategy=? AND end_ts IS NULL",
                          (ts, equity, name))
            c.execute("INSERT INTO lane_segments(strategy,lane,start_ts,start_eq) VALUES(?,?,?,?)",
                      (name, lane, ts, equity))
        self.open[name] = lane

    def close(self, name: str, equity: float, ts: int | None = None):
        """Strategy retired: lock in the result of its current stretch."""
        if name not in self.open:
            return
        with self.store.conn() as c:
            c.execute("UPDATE lane_segments SET end_ts=?, end_eq=? WHERE strategy=? AND end_ts IS NULL",
                      (ts or now_ms(), equity, name))
        self.open.pop(name, None)


    def trade_closed(self, name: str, cash: float, guard: dict) -> str | None:
        """Call after a trade fully closes (strategy back in cash). For PASSED strategies, checks the
        give-back limit on FINISHED trades. Returns a reason to move it off the money side, or None."""
        if self.open.get(name) != PASSED or not guard:
            return None
        with self.store.conn() as c:
            row = c.execute("SELECT id, start_eq, peak_gain, n_trades FROM lane_segments WHERE strategy=? AND end_ts IS NULL",
                            (name,)).fetchone()
            if not row:
                return None
            sid, start_eq, peak, n = row
            gain = cash - start_eq                                   # result of finished trades this stretch
            n, peak = (n or 0) + 1, max(peak or 0.0, gain)
            c.execute("UPDATE lane_segments SET peak_gain=?, n_trades=? WHERE id=?", (peak, n, sid))
        floor = guard.get("floor", 0.05) * guard.get("start_cash", 10_000)
        if gain <= -floor:
            return f"down ${-gain:,.0f} since it joined the passed strategies (limit ${floor:,.0f})"
        if (n >= guard.get("min_trades", 5) and peak >= guard.get("min_peak", 150)
                and gain < peak * (1 - guard.get("give_back", 0.40))):
            return (f"gave back {1 - gain / peak:.0%} of its best profit (${peak:,.0f} -> ${gain:,.0f}); "
                    f"limit {guard.get('give_back', 0.40):.0%}")
        return None


def segments(store: Store, lanes=(PASSED,)) -> pd.DataFrame:
    _ensure(store)
    q = ",".join("?" * len(lanes))
    return store.query(f"SELECT * FROM lane_segments WHERE lane IN ({q}) ORDER BY start_ts", tuple(lanes))


def _strategy_curve(store, name, start, end):
    return store.query("SELECT ts, equity FROM equity WHERE strategy=? AND ts BETWEEN ? AND ? ORDER BY ts",
                       (name, start, end))


def lane_series(store: Store, lanes=(PASSED,), points=400, exclude_retired=False, start_cash=10_000.0):
    """Running result of the given lanes over time.
    Returns {"t": [...], "total": [...], "per": {strategy: [...]}, "live": $, "locked": $, "active": n}.
    exclude_retired=True drops strategies that are retired now (used for the testing area)."""
    seg = segments(store, lanes)
    now = now_ms()
    if exclude_retired and not seg.empty:
        retired = set(store.query("SELECT strategy FROM portfolio WHERE halted = 2").strategy)
        seg = seg[~seg.strategy.isin(retired)]
    if seg.empty:
        return {"t": [], "total": [], "per": {}, "live": 0.0, "locked": 0.0, "active": 0}
    t0 = int(seg.start_ts.min())
    grid = np.unique(np.linspace(t0, now, points).astype("int64"))
    total = np.zeros(len(grid))
    per, live, locked = {}, 0.0, 0.0
    for r in seg.itertuples():
        end = int(r.end_ts) if r.end_ts == r.end_ts and r.end_ts is not None else None
        curve = _strategy_curve(store, r.strategy, int(r.start_ts), end or now)
        contrib = np.zeros(len(grid))
        if not curve.empty:
            eq = pd.merge_asof(pd.DataFrame({"ts": grid}), curve, on="ts", direction="backward")["equity"]
            v = (eq - r.start_eq).fillna(0.0).to_numpy()
            inside = (grid >= r.start_ts) & (grid <= (end or now))
            contrib[inside] = v[inside]
        if end is not None:                                       # stretch over -> result locked in
            final = float(r.end_eq - r.start_eq)
            contrib[grid > end] = final
            locked += final
        else:
            final = float(curve.equity.iloc[-1] - r.start_eq) if not curve.empty else 0.0
            contrib[grid > (curve.ts.iloc[-1] if not curve.empty else now)] = final
            live += final
        total += contrib
        per[r.strategy] = per.get(r.strategy, np.zeros(len(grid))) + contrib
    active = int(seg.end_ts.isna().sum())
    return {"t": grid.tolist(), "total": total.round(2).tolist(), "per": {k: v.round(2).tolist() for k, v in per.items()},
            "live": round(live, 2), "locked": round(locked, 2), "active": active}


def lane_trades(store: Store, lanes=(PASSED,)):
    """Trades that FINISHED while the strategy was in these lanes: (count, wins, list of returns)."""
    from .trades import round_trips_detailed
    seg = segments(store, lanes)
    if seg.empty:
        return 0, 0, []
    fills = store.query("SELECT strategy, ts, side, qty, price, fee FROM fills ORDER BY id")
    rets = []
    for name, g in seg.groupby("strategy"):
        for ret, exit_ts in round_trips_detailed(fills[fills.strategy == name]):
            if ((g.start_ts <= exit_ts) & (g.end_ts.fillna(now_ms() + 1) >= exit_ts)).any():
                rets.append(ret)
    return len(rets), sum(r > 0 for r in rets), rets


def bets(store: Store, cfg, symbols) -> list[list[str]]:
    """Group symbols into separate BETS: ones that move together (daily correlation >= threshold)
    count as one bet. 5 passed tech stocks = 1 bet with real money, not 5."""
    from . import correlation as C
    thr = cfg.get("correlation", {}).get("threshold", 0.7)
    left, groups = list(dict.fromkeys(symbols)), []
    while left:
        seed = left.pop(0)
        g = [seed]
        for s in left[:]:
            c = C.correlation(store, cfg, seed, s)
            if c is not None and c >= thr:
                g.append(s)
                left.remove(s)
        groups.append(g)
    return groups

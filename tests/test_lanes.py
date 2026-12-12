"""Money side: results of passed strategies are locked in when they leave; give-back limit."""
from tb.lanes import LaneTracker, lane_series

H, T0 = 3_600_000, 1_765_000_000_000
GUARD = {"give_back": .4, "min_trades": 5, "min_peak": 150, "floor": .05, "start_cash": 10000}


def _eq(store, name, ts, v):
    with store.conn() as c:
        c.execute("INSERT OR REPLACE INTO equity VALUES(?,?,?)", (ts, name, v))


def test_give_back_locks_result(store):
    lt = LaneTracker(store)
    cash = 10_000.0
    lt.update("A", "promoted", cash, T0); _eq(store, "A", T0, cash)
    why, ts = None, T0
    for k, d in enumerate([60, 50, 40, 50, 50, -40, -50, -60], 1):
        cash += d; ts = T0 + k * H; _eq(store, "A", ts, cash)
        why = lt.trade_closed("A", cash, GUARD)
        if why:
            lt.update("A", "watch", cash, ts)
            break
    assert why and "gave back" in why and cash - 10_000 == 100
    for k in range(1, 4):                      # keeps losing in the testing area
        _eq(store, "A", ts + k * H, cash - 30 * k)
    p = lane_series(store, ("promoted",))
    assert p["total"][-1] == 100 and p["locked"] == 100      # locked in, later losses don't touch it
    t = lane_series(store, ("watch",))
    assert t["total"][-1] == -90


def test_floor(store):
    lt = LaneTracker(store)
    lt.update("B", "promoted", 10_000, T0)
    assert lt.trade_closed("B", 9_600, GUARD) is None
    assert "down" in lt.trade_closed("B", 9_490, GUARD)


def test_small_profit_noise_ignored(store):
    lt = LaneTracker(store)
    lt.update("C", "promoted", 10_000, T0)
    for c in (10_010, 10_020, 10_030, 10_040, 10_050, 10_010):     # peak only $50: limit doesn't apply
        assert lt.trade_closed("C", c, GUARD) is None

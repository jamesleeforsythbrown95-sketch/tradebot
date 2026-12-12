"""Road to real money: checks per passed strategy."""
from tb.lanes import LaneTracker
from tb.road import luck_test, road, road_text

T0 = 1_765_000_000_000


def test_luck_test():
    assert luck_test([0.01] * 5)[0] == "wait"
    assert luck_test([0.02, 0.03, 0.01, 0.02, 0.025, 0.015, 0.02, 0.03, 0.01, 0.02])[0] == "pass"
    assert luck_test([0.05, -0.04, 0.03, -0.05, 0.04, -0.03, 0.02, -0.04, 0.05, -0.03])[0] == "fail"


def _fill(store, name, sym, side, qty, price, ts):
    with store.conn() as c:
        c.execute("INSERT INTO fills(ts,strategy,symbol,side,qty,price,fee) VALUES(?,?,?,?,?,?,0)",
                  (ts, name, sym, side, qty, price))


def test_road_rows(cfg, store, monkeypatch):
    monkeypatch.setattr("tb.correlation.correlation", lambda *a, **k: 0.9)      # everything = one bet
    lt = LaneTracker(store)
    for name, sym, gain in (("ma_cross_qqq", "QQQ", 0.02), ("breakout_xlk", "XLK", -0.01)):
        with store.conn() as c:
            c.execute("INSERT INTO portfolio(strategy,symbol,cash,qty,entry_price,stop,peak_equity,day,day_start_equity,"
                      "halted,last_bar_ts,updated) VALUES(?,?,?,0,0,0,10000,'',10000,0,0,0)", (name, sym, 10_000))
        lt.update(name, "promoted", 10_000, T0)
        for k in range(12):
            _fill(store, name, sym, "buy", 10, 100, T0 + k * 10)
            _fill(store, name, sym, "sell", 10, 100 * (1 + gain + 0.001 * (k % 3)), T0 + k * 10 + 5)
        with store.conn() as c:
            c.execute("UPDATE portfolio SET cash=? WHERE strategy=?", (10_000 + 12 * 1000 * gain, name))
    rows = {r["name"]: r for r in road(store, cfg)}
    q, x = rows["ma_cross_qqq"], rows["breakout_xlk"]
    assert q["trades"] == 12 and q["progress"] == 0.4
    assert next(c for c in q["checks"] if c["name"] == "Not luck")["ok"] is True
    assert next(c for c in q["checks"] if c["name"] == "Its own bet")["ok"] is True
    assert next(c for c in x["checks"] if c["name"] == "Its own bet")["ok"] is False     # same bet, worse
    assert not q["ready"]                                                             # 12/30 trades
    assert any("ma_cross_qqq" in line for line in road_text(store, cfg))

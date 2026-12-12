"""Stock symbols Alpaca rejects are skipped instead of breaking the whole batch; passed strategies grouped into bets."""
import requests

from tb import stocks


def test_bad_symbol_skipped(store, monkeypatch):
    def fake(syms, start, end=None, timeframe="1Day"):
        if "BADX" in syms:
            raise requests.HTTPError("invalid symbol")
        return {s: [] for s in syms}
    monkeypatch.setattr(stocks, "fetch_bars", fake)
    stocks._bad.clear()
    out = stocks._safe_fetch(store, ["AAPL", "BADX", "MSFT"], None)
    assert set(out) == {"AAPL", "MSFT"} and "BADX" in stocks._bad
    assert "BADX" not in stocks.symbols({"stocks": {"symbols": ["AAPL", "BADX"]}})
    stocks._bad.clear()


def test_passed_bets(cfg, store, monkeypatch):
    from tb import lanes
    monkeypatch.setattr("tb.correlation.correlation",
                        lambda st, c, a, b, min_days=25: 0.9 if {a, b} <= {"QQQ", "XLK", "MSFT"} else 0.1)
    groups = lanes.bets(store, cfg, ["QQQ", "XLK", "GLD", "MSFT", "JPM"])
    assert sorted(map(sorted, groups)) == [["GLD"], ["JPM"], ["MSFT", "QQQ", "XLK"]]

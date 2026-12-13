"""Live paper trader: exits must always be checked (regression for the 13 Dec step-aside bug),
profit-taking stages, no instant re-entry, comparison twins."""
import pandas as pd
import pytest

from tb import cli, paper
from tb import stocks as sm


@pytest.fixture
def trader(store, cfg, alerts, monkeypatch):
    cli.demo_data(store, cfg, days=40, n_coins=1)
    sym = store.query("SELECT DISTINCT symbol FROM candles").symbol[0]
    sig = {"v": 1}
    monkeypatch.setattr(paper, "make_target", lambda n, df, p: pd.Series(sig["v"], index=df.index))
    pt = paper.PaperTrader(store, cfg)
    ex = sm.exchange_for(cfg, sym)
    last = store.query(f"SELECT close FROM candles WHERE symbol='{sym}' ORDER BY ts DESC LIMIT 1").close[0]

    def run(strategy="breakout", name="t1", status="promoted", params=None):
        s = {"name": name, "strategy": strategy, "symbol": sym, "timeframe": "1h", "params": params or {}, "status": status}
        return s
    def at(s, price):
        store.set_ticker(ex, sym, price)
        pt.step(s)
        return pt._load(s["name"])
    return pt, run, at, float(last), sig, sym


@pytest.mark.parametrize("strategy", ["breakout", "crash_rebound", "mean_reversion", "funding_reversion", "fear_bounce"])
def test_stop_loss_always_checked(trader, strategy):
    pt, run, at, px, sig, _ = trader
    s = run(strategy)
    p = at(s, px)
    assert p["qty"] > 0
    p = at(s, p["entry_price"] * 0.85)
    assert p["qty"] == 0, f"stop-loss ignored for {strategy}"


@pytest.mark.parametrize("strategy", ["breakout", "funding_reversion", "ma_cross"])
def test_take_profit_always_checked(trader, strategy):
    pt, run, at, px, sig, _ = trader
    s = run(strategy)
    e = at(s, px)["entry_price"]
    at(s, e * 1.02)
    p = at(s, e * 1.09)
    assert p["partial_done"] == 1 and 0 < p["qty"], "half should be sold at +8%"


def test_full_journey_and_no_rebuy(trader, store):
    pt, run, at, px, sig, _ = trader
    s = run()
    e = at(s, px)["entry_price"]
    for m in (1.04, 1.06, 1.09, 1.15, 1.20):
        p = at(s, e * m)
    assert p["stop"] > e * 1.10                    # trailing stop followed the price up
    p = at(s, e * 1.12)                            # dip -> rest sold
    assert p["qty"] == 0 and p["wait_reset"] == 1
    p = at(s, e * 1.11)                            # same buy signal still on -> no rebuy
    assert p["qty"] == 0
    from tb.trades import round_trips
    r = round_trips(store.query("SELECT side, qty, price, fee FROM fills WHERE strategy='t1' ORDER BY id"))
    assert len(r) == 1 and r[0] > 0.08


def test_step_aside_only_when_news_is_due(trader, store, monkeypatch):
    pt, run, at, px, sig, _ = trader
    s = run("breakout")
    e = at(s, px)["entry_price"]
    monkeypatch.setattr(paper.events, "upcoming_macro", lambda *a, **k: (123, "CPI"))
    p = at(s, e * 0.999)                           # news due, not in profit -> steps aside
    assert p["qty"] == 0


def test_twin_can_share_coin(trader):
    pt, run, at, px, sig, _ = trader
    a = run("fear_bounce", "exp_fear_bounce_btc", "experimental")
    b = run("fear_bounce", "exp_fear_bounce_btc_hold", "experimental", {"profit_exits": False})
    assert at(a, px)["qty"] > 0
    assert at(b, px)["qty"] > 0


def test_shadow_uses_profit_rules_and_counts_portfolio_full(trader, store, monkeypatch):
    """A trade blocked only because the portfolio was full is tracked with the same exits and counts
    toward the strategy's own record."""
    pt, run, at, px, sig, _ = trader
    s = run("breakout", "full_one")
    monkeypatch.setattr(paper.PaperTrader, "_portfolio_veto",
                        lambda self, *a, **k: "portfolio already has 12 open trades (max 12)")
    p = at(s, px)
    assert p["qty"] == 0
    sh = store.query("SELECT * FROM shadow WHERE strategy='full_one'")
    assert len(sh) == 1 and sh.kind[0] == "limit"
    e = sh.entry_price[0]
    for m in (1.04, 1.09, 1.15, 1.20, 1.12):
        at(s, e * m)
    sh = store.query("SELECT * FROM shadow WHERE strategy='full_one'")
    assert sh.exit_ts.notna()[0] and sh.part_done[0] == 1 and sh.ret[0] > 0.08
    from tb.scoreboard import scoreboard
    row = scoreboard(store, pt.cfg).set_index("name").loc["full_one"]
    assert row["Record trades"] == 1 and row["Trades"] == 0


def test_rule_blocks_not_counted(trader, store, monkeypatch):
    pt, run, at, px, sig, _ = trader
    s = run("breakout", "news_one")
    monkeypatch.setattr(paper.PaperTrader, "_portfolio_veto", lambda self, *a, **k: "📅 big US news (CPI): no new trades")
    at(s, px)
    assert store.query("SELECT kind FROM shadow WHERE strategy='news_one'").kind[0] == "rule"


def test_retiring_closes_open_shadow_and_report_shows_open(trader, store, monkeypatch, cfg):
    pt, run, at, px, sig, sym = trader
    s = run("breakout", "gone_soon")
    monkeypatch.setattr(paper.PaperTrader, "_portfolio_veto", lambda self, *a, **k: "📅 big US news (CPI): no new trades")
    at(s, px)
    from tb.report import claude_report
    assert "gone_soon" in claude_report(store, cfg, 24) and "nan" not in claude_report(store, cfg, 24).split("SHADOW")[1][:400]
    monkeypatch.setattr(pt, "strategies", lambda: [])
    pt.retire_dropped([])
    sh = store.query("SELECT exit_reason, ret FROM shadow WHERE strategy='gone_soon'")
    assert sh.exit_reason[0] == "strategy retired" and sh.ret[0] == sh.ret[0]


def test_alpaca_retries_connection_hiccups(monkeypatch):
    import requests
    from tb import stocks
    calls = {"n": 0}
    class R:
        def raise_for_status(self): pass
        def json(self): return {"ok": 1}
    def fake(*a, **k):
        calls["n"] += 1
        if calls["n"] < 3:
            raise requests.ConnectTimeout("slow")
        return R()
    monkeypatch.setattr(stocks.requests, "get", fake)
    monkeypatch.setattr(stocks.time, "sleep", lambda s: None)
    monkeypatch.setattr(stocks, "_headers", lambda: {})
    assert stocks._get("https://x") == {"ok": 1} and calls["n"] == 3

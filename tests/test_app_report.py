"""The phone app's endpoints and the daily report work, and the report stays fast with lots of history."""
import importlib
import time

import pytest


@pytest.fixture
def client(cfg, store, monkeypatch):
    from tb import cli
    cli.demo_data(store, cfg, days=30, n_coins=2)
    monkeypatch.setenv("DASHBOARD_PASSWORD", "test-pass")
    import server
    importlib.reload(server)
    from fastapi.testclient import TestClient
    c = TestClient(server.app)
    assert c.post("/api/login", json={"password": "test-pass"}).status_code == 200
    return c


@pytest.mark.parametrize("path", ["summary", "equity?days=30", "lanes", "road", "positions", "trades?limit=5", "scoreboard",
                                  "markets", "intel", "risk", "lab", "activity", "report?hours=24"])
def test_endpoints(client, path):
    r = client.get("/api/" + path)
    assert r.status_code == 200, (path, r.text[:300])


def test_login_required(cfg, store, monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "test-pass")
    import server
    importlib.reload(server)
    from fastapi.testclient import TestClient
    assert TestClient(server.app).get("/api/summary").status_code == 401


def test_report_fast_with_big_history(store, cfg):
    """Regression: the report took ~9 minutes once equity history grew (13 Dec)."""
    import numpy as np
    t0 = 1_765_000_000_000
    rows = [(t0 + m * 60_000, f"s{k}", 10_000 + float(np.sin(m / 50))) for m in range(14 * 1440) for k in range(15)]
    with store.conn() as c:
        c.executemany("INSERT INTO equity VALUES(?,?,?)", rows)
        for k in range(15):
            c.execute("INSERT INTO portfolio(strategy,symbol,cash,qty,entry_price,stop,peak_equity,day,day_start_equity,"
                      "halted,last_bar_ts,updated) VALUES(?,?,10000,0,0,0,10000,'',10000,0,0,0)", (f"s{k}", "BTC/USDT"))
    from tb.report import claude_report, daily_summary
    t = time.time()
    text = claude_report(store, cfg, 24)
    assert time.time() - t < 20 and "== PORTFOLIO ==" in text
    assert "Tradebot daily summary" in daily_summary(store, cfg)

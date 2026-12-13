"""Telegram commands."""
from tb.telegram_bot import handle


def test_commands(cfg, store):
    assert "status" in handle(store, cfg, "/help")
    assert "Running" in handle(store, cfg, "status") or "KILL" in handle(store, cfg, "status")
    assert "No trades" in handle(store, cfg, "trades")
    assert "Road to real money" in handle(store, cfg, "road")
    assert "Tradebot daily summary" in handle(store, cfg, "report")
    assert "didn't get" in handle(store, cfg, "hello")


def test_stop_needs_confirmation(cfg, store):
    assert "first" in handle(store, cfg, "stop yes")           # no 'stop' yet
    assert store.control("kill_switch", "0") == "0"
    assert "confirm" in handle(store, cfg, "/STOP")
    assert "ON" in handle(store, cfg, "stop yes")
    assert store.control("kill_switch") == "1"
    assert "resumed" in handle(store, cfg, "resume")
    assert store.control("kill_switch") == "0"

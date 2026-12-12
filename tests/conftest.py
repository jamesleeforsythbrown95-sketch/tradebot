"""Shared test setup: a throwaway config, database and reports folder for every test."""
import sys
from pathlib import Path

import pandas as pd
import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    c = yaml.safe_load((ROOT / "config.yaml").read_text())
    c["db_path"] = str(tmp_path / "test.db")
    c["reports_dir"] = str(tmp_path / "reports")
    (tmp_path / "reports").mkdir()
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(c))
    monkeypatch.setenv("TB_CONFIG", str(p))
    for k in ("TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID", "REPORTS_REPO", "REPORTS_TOKEN", "ALPACA_KEY_ID"):
        monkeypatch.setenv(k, "")
    return c


@pytest.fixture
def store(cfg):
    from tb.storage import Store
    return Store(cfg["db_path"])


@pytest.fixture
def alerts(monkeypatch):
    """Capture Telegram messages instead of sending them."""
    from tb import alerts as A
    sent = []
    monkeypatch.setattr(A, "send", lambda m: sent.append(m) or True)
    return sent


def make_df(path, freq="h", start="2026-01-01"):
    idx = pd.date_range(start, periods=len(path), freq=freq, tz="UTC")
    return pd.DataFrame({"open": path, "high": [p * 1.002 for p in path], "low": [p * 0.998 for p in path],
                         "close": path, "volume": 1.0}, index=idx)

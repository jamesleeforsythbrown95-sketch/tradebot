"""Research bot: recipes are validated data (never code), evaluated safely, tested by the Lab, dropped when failing."""
import json
import sys
import types

import numpy as np
import pandas as pd
import pytest

from conftest import make_df
from tb import recipes as RC
from tb import research as RS

GOOD = {"id": "Deep-Dip!", "name": "Deep dip", "idea": "Oversold bounces in uptrends", "market": "crypto",
        "entry": [{"block": "rsi", "len": 14, "op": "<", "value": 25}, {"block": "market_up", "op": ">", "value": 0.5}],
        "exit": [{"block": "rsi", "len": 14, "op": ">", "value": 55}], "max_hold_bars": 48}


def test_validate_cleans_and_rejects():
    r = RC.validate(GOOD)
    assert r["id"] == "deepdip" and len(r["entry"]) == 2
    bad = [
        {**GOOD, "market": "forex"},
        {**GOOD, "entry": [{"block": "__import__", "op": "<", "value": 1}]},       # not a block
        {**GOOD, "entry": [{"block": "rsi", "op": "<", "value": 25}]},              # missing len
        {**GOOD, "entry": [{"block": "rsi", "len": 14, "op": "==", "value": 25}]},  # bad op
        {**GOOD, "entry": [{"block": "rsi", "len": 14, "op": "<", "value": 500}]},  # out of range
        {**GOOD, "market": "stocks", "entry": [{"block": "fear_greed", "op": "<", "value": 20}]},  # crypto-only block
        {**GOOD, "exit": [], "max_hold_bars": None},                                # no way out
    ]
    for b in bad:
        with pytest.raises(RC.RecipeError):
            RC.validate(b)


def test_recipe_target_trades_and_max_hold():
    path = np.concatenate([np.linspace(100, 80, 60), np.linspace(80, 100, 60), np.full(80, 100.0)])
    df = make_df(path)
    df["btc_up"] = 1.0
    r = RC.validate({**GOOD, "max_hold_bars": 10})
    t = RC.recipe_target(df, r)
    assert t.sum() > 0
    runs = (t.diff().fillna(0) == 1).sum()
    assert runs >= 1 and t.groupby((t != t.shift()).cumsum()).sum().max() <= 10   # max hold respected


def test_lab_tests_recipes(cfg, store):
    from tb import cli
    from tb.backtest import run_lab
    cfg["lab"]["min_bars"] = 500
    cli.demo_data(store, cfg, days=700, n_coins=1)
    RC.save_book(cfg, [{**RC.validate(GOOD), "status": "active"}])
    _, results = run_lab(store, cfg, strategies=None)
    assert any(r["strategy"] == "recipe_deepdip" for r in results)


def test_research_adds_validated_recipes_and_drops_failures(cfg, store, monkeypatch, alerts):
    reply = json.dumps({"recipes": [GOOD, {"id": "evil", "market": "crypto",
                                          "entry": [{"block": "os.system", "op": "<", "value": 1}]}]})
    fake = types.SimpleNamespace(Anthropic=lambda api_key: types.SimpleNamespace(messages=types.SimpleNamespace(
        create=lambda **k: types.SimpleNamespace(content=[types.SimpleNamespace(type="text", text=reply)]))))
    monkeypatch.setitem(sys.modules, "anthropic", fake)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    out = RS.run_research(store, cfg)
    assert [r["id"] for r in out["added"]] == ["deepdip"] and len(out["rejected"]) == 1
    assert store.control("lab_request") == "1"
    assert any("Research bot" in m for m in alerts)
    # two failed Lab runs -> dropped
    for k, created in enumerate(("20261214_000000", "20261221_000000")):
        lab = {"created": created, "results": [{"strategy": "recipe_deepdip", "symbol": "BTC/USDT", "gates_failed": 4,
                                                "verdict": {"promote_to_paper": False},
                                                "out_of_sample": {"sharpe": -0.5, "total_return": -0.1}}]}
        json.dump(lab, open(f"{cfg['reports_dir']}/lab_{created}.json", "w"))
        RS.update_book_from_lab(cfg)
    assert RC.load_book(cfg)[0]["status"] == "dropped"


def test_research_skips_without_key(cfg, store, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert RS.run_research(store, cfg)["skipped"]

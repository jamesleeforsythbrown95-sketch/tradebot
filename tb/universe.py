"""Coin universe: the top-N liquid spot coins on the exchange, refreshed weekly."""
from .storage import Store, now_ms

STABLES = {"USDC", "FDUSD", "TUSD", "DAI", "USDP", "BUSD", "USDE", "PYUSD", "EUR", "EURI", "AEUR",
           "GBP", "TRY", "BRL", "USDS", "USD1", "RLUSD", "XUSD", "BFUSD", "WBTC", "WBETH", "BNSOL", "PAXG"}
LEVERAGED = ("UP", "DOWN", "BULL", "BEAR")


def slippage_for_rank(rank: int, base_bps: float) -> float:
    """Smaller coins have thinner order books -> assume worse fills."""
    return base_bps if rank <= 5 else base_bps * 2 if rank <= 15 else base_bps * 4


def refresh_universe(store: Store, cfg: dict, ex) -> list[dict]:
    ucfg = cfg["universe"]
    ex.load_markets()
    tickers = ex.fetch_tickers()
    cands = []
    for sym, t in tickers.items():
        m = ex.markets.get(sym)
        if not m or not m.get("spot") or not m.get("active", True) or m.get("quote") != "USDT":
            continue
        base = m["base"]
        if base in STABLES or any(base.endswith(x) and len(base) > len(x) for x in LEVERAGED):
            continue
        cands.append((sym, float(t.get("quoteVolume") or 0)))
    cands.sort(key=lambda x: -x[1])

    chosen = []
    min_age_ms = ucfg["min_history_days"] * 86_400_000
    for sym, vol in cands:
        if len(chosen) >= ucfg["size"]:
            break
        try:  # old enough? (first daily candle at least min_history_days ago)
            rows = ex.fetch_ohlcv(sym, "1d", since=now_ms() - min_age_ms - 30 * 86_400_000, limit=2)
            if not rows or rows[0][0] > now_ms() - min_age_ms:
                continue
        except Exception:
            continue
        chosen.append((sym, vol))
    for must in ucfg.get("always", []):
        if must not in [c[0] for c in chosen]:
            chosen.insert(0, (must, dict(cands).get(must, 0)))
    chosen = chosen[: max(ucfg["size"], len(ucfg.get("always", [])))]

    rows = [{"symbol": s, "rank": i + 1, "quote_volume": v,
             "slippage_bps": slippage_for_rank(i + 1, cfg["costs"]["slippage_bps"])}
            for i, (s, v) in enumerate(chosen)]
    store.set_universe(rows)
    store.event("info", "universe", f"Coin list refreshed: {len(rows)} coins ({', '.join(r['symbol'].split('/')[0] for r in rows)})")
    return rows


def active_symbols(store: Store, cfg: dict) -> list[str]:
    u = store.universe()
    return [r["symbol"] for r in u] if u else list(cfg["symbols"])


def cfg_for(cfg: dict, store: Store, symbol: str) -> dict:
    """Config copy with this coin's slippage."""
    slip = {r["symbol"]: r["slippage_bps"] for r in store.universe(active_only=False)}.get(symbol)
    if slip is None:
        return cfg
    c = dict(cfg)
    c["costs"] = {**cfg["costs"], "slippage_bps": slip}
    return c

"""Live paper trader. Runs every configured strategy on the live feed with fake money,
using the same strategy functions, cost model and risk manager as the backtester.
Every decision is stored so live results can later be compared with backtest expectations."""
import json
import time
from datetime import datetime, timezone

from . import alerts
from . import risk as R
from .config import TF_MS
from .indicators import atr
from .storage import Store, now_ms
from .strategies import REGISTRY

HISTORY_BARS = 600


def _utc_day(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d")


class PaperTrader:
    def __init__(self, store: Store, cfg: dict):
        self.store, self.cfg = store, cfg
        for s in cfg["paper"]["strategies"]:
            self._ensure(s)

    # -- state ------------------------------------------------------------
    def _ensure(self, s):
        with self.store.conn() as c:
            if not c.execute("SELECT 1 FROM portfolio WHERE strategy=?", (s["name"],)).fetchone():
                cash = float(self.cfg["paper"]["starting_cash"])
                c.execute("INSERT INTO portfolio VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                          (s["name"], s["symbol"], cash, 0.0, 0.0, 0.0, cash, "", cash, 0, 0, now_ms()))

    def _load(self, name):
        with self.store.conn() as c:
            c.row_factory = lambda cur, row: {d[0]: v for d, v in zip(cur.description, row)}
            return c.execute("SELECT * FROM portfolio WHERE strategy=?", (name,)).fetchone()

    def _save(self, p):
        p["updated"] = now_ms()
        cols = list(p)
        with self.store.conn() as c:
            c.execute(f"UPDATE portfolio SET {','.join(f'{k}=?' for k in cols)} WHERE strategy=?",
                      [p[k] for k in cols] + [p["strategy"]])

    def _fill(self, p, side, qty, price, fee, reason):
        with self.store.conn() as c:
            c.execute("INSERT INTO fills(ts,strategy,symbol,side,qty,price,fee,reason) VALUES(?,?,?,?,?,?,?,?)",
                      (now_ms(), p["strategy"], p["symbol"], side, qty, price, fee, reason))
        msg = f"[PAPER] {p['strategy']}: {side.upper()} {qty:.6f} {p['symbol']} @ {price:,.2f} ({reason})"
        self.store.event("trade", p["strategy"], msg)
        alerts.send(msg)

    # -- trading ----------------------------------------------------------
    def _buy(self, p, price, atr_value):
        costs, fee = self.cfg["costs"], self.cfg["costs"]["fee_rate"]
        fill = R.buy_fill(price, costs)
        qty, stop = R.position_size(p["cash"], fill, atr_value, self.cfg["risk"])
        if qty <= 0:
            return
        qty = min(qty, p["cash"] / (fill * (1 + fee)))
        fee_amt = qty * fill * fee
        p["cash"] -= qty * fill + fee_amt
        p.update(qty=qty, entry_price=fill, stop=stop)
        self._fill(p, "buy", qty, fill, fee_amt, f"signal; stop {stop:,.2f}")

    def _sell(self, p, price, reason):
        fill = R.sell_fill(price, self.cfg["costs"])
        proceeds = p["qty"] * fill
        fee_amt = proceeds * self.cfg["costs"]["fee_rate"]
        p["cash"] += proceeds - fee_amt
        self._fill(p, "sell", p["qty"], fill, fee_amt, reason)
        p.update(qty=0.0, entry_price=0.0, stop=0.0)

    def step(self, s, now=None):
        now = now or now_ms()
        p = self._load(s["name"])
        ex, sym, tf = self.cfg["exchange"], s["symbol"], s["timeframe"]
        df = self.store.candles(ex, sym, tf, limit=HISTORY_BARS + 1)
        df = df[df["ts"] + TF_MS[tf] <= now]                      # closed bars only
        if len(df) < 50:
            return
        tick = self.store.ticker(ex, sym)
        price = tick[1] if tick and tick[1] and 0 <= now - tick[0] < 120_000 else float(df["close"].iloc[-1])

        equity = p["cash"] + p["qty"] * price
        day = _utc_day(now)
        if p["day"] != day:
            p["day"], p["day_start_equity"] = day, equity
        p["peak_equity"] = max(p["peak_equity"], equity)
        killed = self.store.control("kill_switch", "0") == "1"

        # 1) hard exits: kill switch, max drawdown, protective stop
        if p["qty"] > 0 and killed:
            self._sell(p, price, "KILL SWITCH")
        elif p["qty"] > 0 and price <= p["stop"]:
            self._sell(p, price, "stop")
        if not p["halted"] and R.drawdown_breached(p["cash"] + p["qty"] * price, p["peak_equity"], self.cfg["risk"]):
            if p["qty"] > 0:
                self._sell(p, price, "max drawdown - strategy halted")
            p["halted"] = 1
            self.store.event("risk", s["name"], "Max drawdown breached: strategy halted until manually reset")
            alerts.send(f"[RISK] {s['name']} halted: max drawdown breached")

        # 2) new closed bar -> evaluate strategy
        last_ts = int(df["ts"].iloc[-1])
        if last_ts > (p["last_bar_ts"] or 0):
            target = int(REGISTRY[s["strategy"]](df, **s.get("params", {})).iloc[-1])
            a = float(atr(df).iloc[-1])
            with self.store.conn() as c:
                c.execute("INSERT INTO signals(ts,strategy,symbol,signal,price,detail) VALUES(?,?,?,?,?,?)",
                          (last_ts, s["name"], sym, target, price, json.dumps({"atr": round(a, 2)})))
            if p["qty"] > 0 and target == 0:
                self._sell(p, price, "signal exit")
            elif p["qty"] == 0 and target == 1:
                blocked = (killed and "kill switch") or (p["halted"] and "halted") or \
                    (R.daily_loss_breached(p["cash"], p["day_start_equity"], self.cfg["risk"]) and "daily loss limit")
                if blocked:
                    self.store.event("risk", s["name"], f"Entry vetoed by risk manager: {blocked}")
                else:
                    self._buy(p, price, a)
            p["last_bar_ts"] = last_ts

        equity = p["cash"] + p["qty"] * price
        with self.store.conn() as c:
            c.execute("INSERT OR REPLACE INTO equity VALUES(?,?,?)", (now // 60_000 * 60_000, s["name"], equity))
        self._save(p)

    def run_forever(self):
        self.store.event("info", "paper", "Paper trader started")
        while True:
            for s in self.cfg["paper"]["strategies"]:
                try:
                    self.step(s)
                except Exception as e:
                    self.store.event("error", s["name"], f"{type(e).__name__}: {e}"[:500])
            self.store.heartbeat("paper")
            time.sleep(self.cfg["paper"]["poll_seconds"])

"""Live paper trader. Runs strategies on the live feed with fake money, using the same
strategy code, cost model and risk manager as the backtester.

Which strategies run: pinned ones from config.yaml + whatever the Strategy Lab selected
(reports/paper_auto.json). Strategies the Lab drops are closed out and retired automatically.
Every decision is stored so live results can be compared with what the backtest predicted."""
import json
import os
import time
from datetime import datetime, timezone

from . import alerts
from . import risk as R
from .config import TF_MS
from .indicators import atr
from .report import maybe_send_daily
from .config import AUTO_FILES, auto_file_for
from .storage import Store, now_ms
from .strategies import NICE_NAMES, make_target
from .features import load as load_features
from .universe import cfg_for as _crypto_cfg_for
from . import correlation, events
from . import stocks as stocks_mod

HISTORY_BARS = 600


def shadow_kind(blocked_by: str) -> str:
    """'limit' = blocked only because the paper PORTFOLIO was full / doubled up (open-trade cap, one
    strategy per coin, trades that move together). Says nothing about the strategy itself, so these
    shadow trades count toward the strategy's own record. 'rule' = a deliberate safety rule (news,
    crash guard) that would apply with real money too: tracked, but not counted."""
    b = blocked_by or ""
    return "limit" if ("open trades (max" in b or "one strategy per coin" in b or "move together" in b) else "rule"
ACTIVE, HALTED, RETIRED = 0, 1, 2


def cfg_for(cfg, store, sym):
    if stocks_mod.is_stock(sym):
        from .backtest import stock_cfg
        return stock_cfg(cfg)
    return _crypto_cfg_for(cfg, store, sym)


def _px(x):
    """Readable price: $46,137.90 / $61.74 / $0.003412 (never scientific notation)."""
    return f"${x:,.2f}" if x >= 1 else f"${x:.6f}".rstrip("0")


def _utc_day(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d")


class PaperTrader:
    def __init__(self, store: Store, cfg: dict):
        self.store, self.cfg = store, cfg
        self._auto_cache = {}
        self._blocked = {}
        self._stepped = {}
        from .lanes import LaneTracker
        self.lanes = LaneTracker(store)        # remembers which lane each strategy was in, and when

    # -- which strategies are live ------------------------------------------
    def _load_auto(self, fname, label):
        path = os.path.join(self.cfg["reports_dir"], fname)
        try:
            m = os.path.getmtime(path)
            cached = self._auto_cache.get(fname)
            if not cached or cached[0] != m:
                strats = json.load(open(path)).get("strategies", [])
                self._auto_cache[fname] = (m, strats)
                self.store.event("info", "paper", f"Loaded {len(strats)} {label} strategies chosen by the Lab")
            return self._auto_cache[fname][1]
        except FileNotFoundError:
            return []

    def strategies(self):
        all_auto = self._load_auto("paper_auto.json", "crypto")
        if stocks_mod.enabled():
            all_auto = all_auto + self._load_auto("paper_auto_stocks.json", "stock")
            all_auto = all_auto + self._load_auto("paper_auto_stocks_1h.json", "hourly stock")
        from .backtest import load_blocklist
        blocked = load_blocklist(self.cfg)
        auto = [s for s in all_auto if s["name"] not in blocked]
        demoted = json.loads(self.store.control("passed_demoted", "{}") or "{}")
        if demoted:
            lab_time = {}
            for fname in AUTO_FILES:
                try:
                    lab_time[fname] = os.path.getmtime(os.path.join(self.cfg["reports_dir"], fname)) * 1000
                except OSError:
                    pass
            def lab_ran(s):     # when this strategy's Lab (crypto or stock) last chose its line-up
                return lab_time.get(auto_file_for(s["symbol"], s.get("timeframe", "1d")), 0)
            auto = [{**s, "status": "watch", "note": "gave back too much profit; returns if the Lab passes it again"}
                    if s.get("status") == "promoted" and demoted.get(s["name"], 0) > lab_ran(s) else s for s in auto]
        pinned = [{**s, "status": "pinned"} for s in self.cfg["paper"].get("strategies") or []]
        # experimental lane: trade live with PAPER money to learn, even without passing the Lab
        for e in self.cfg["paper"].get("experimental") or []:
            for sym in e["symbols"]:
                tag = f"_{e['tag']}" if e.get("tag") else ""
                pinned.append({"name": f"exp_{e['strategy']}_{sym.split('/')[0]}{tag}".lower(), "strategy": e["strategy"],
                               "symbol": sym, "timeframe": "1h", "params": e.get("params", {}), "status": "experimental"})
        seen, out = set(), []
        for s in pinned + auto:
            if s["name"] not in seen:
                seen.add(s["name"]); out.append(s)
        return out

    def market_is_open(self):
        return stocks_mod.market_open()

    # -- state ----------------------------------------------------------------
    def _ensure(self, s):
        with self.store.conn() as c:
            row = c.execute("SELECT halted FROM portfolio WHERE strategy=?", (s["name"],)).fetchone()
            if not row:
                cash = float(self.cfg["paper"]["starting_cash"])
                c.execute("INSERT INTO portfolio(strategy,symbol,cash,qty,entry_price,stop,peak_equity,day,"
                          "day_start_equity,halted,last_bar_ts,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                          (s["name"], s["symbol"], cash, 0.0, 0.0, 0.0, cash, "", cash, ACTIVE, 0, now_ms()))
            elif row[0] == RETIRED:
                c.execute("UPDATE portfolio SET halted=? WHERE strategy=?", (ACTIVE, s["name"]))
        if not row:
            self.store.event("info", s["name"], f"New paper strategy: {NICE_NAMES.get(s['strategy'], s['strategy'])} on {s['symbol']} ({s.get('status')})")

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

    def _price(self, sym, fallback):
        tick = self.store.ticker(stocks_mod.exchange_for(self.cfg, sym), sym)
        return tick[1] if tick and tick[1] and 0 <= now_ms() - tick[0] < 120_000 else fallback

    def _fill(self, p, side, qty, price, fee, reason):
        regime = ""
        if side == "buy":
            try:
                from .regime import current
                regime = current(self.store, self.cfg, "stocks" if stocks_mod.is_stock(p["symbol"]) else "crypto")
            except Exception:                                    # noqa: BLE001
                regime = ""
        with self.store.conn() as c:
            c.execute("INSERT INTO fills(ts,strategy,symbol,side,qty,price,fee,reason,regime) VALUES(?,?,?,?,?,?,?,?,?)",
                      (now_ms(), p["strategy"], p["symbol"], side, qty, price, fee, reason, regime))
        coin = p["symbol"].split("/")[0]
        if side == "buy":
            msg = f"🟢 PAPER BUY {coin} @ {_px(price)}\n{p['strategy']} · {reason}"
        else:
            pnl = (price / p["entry_price"] - 1) if p["entry_price"] else 0
            msg = f"{'✅' if pnl > 0 else '🔴'} PAPER SELL {coin} @ {_px(price)} ({pnl:+.1%})\n{p['strategy']} · {reason}"
        self.store.event("trade", p["strategy"], msg.replace("\n", " · "))
        alerts.send(msg)

    # -- shadow trades ----------------------------------------------------------
    # When a SAFETY RULE blocks a buy, record what WOULD have happened (no money involved),
    # using the same entry costs, safety stop and exit signal. Kill switch / halted strategies
    # don't create shadows: those are deliberate stops, not missed opportunities.
    def _shadow_open(self, name):
        with self.store.conn() as c:
            return c.execute("SELECT id, entry_price, stop, high, part_done, part_ret FROM shadow "
                             "WHERE strategy=? AND exit_ts IS NULL", (name,)).fetchone()

    def _shadow_start(self, s, price, atr_value, cfg, blocked_by):
        if self._shadow_open(s["name"]):
            return
        fill = R.buy_fill(price, cfg["costs"])
        _, stop = R.position_size(10_000, fill, atr_value, cfg["risk"])
        with self.store.conn() as c:
            c.execute("INSERT INTO shadow(strategy,symbol,entry_ts,entry_price,stop,blocked_by,high,kind) VALUES(?,?,?,?,?,?,?,?)",
                      (s["name"], s["symbol"], now_ms(), fill, stop, blocked_by, fill, shadow_kind(blocked_by)))

    def _shadow_close(self, name, price, reason, cfg):
        sh = self._shadow_open(name)
        if not sh:
            return
        fee = cfg["costs"]["fee_rate"]
        exit_px = R.sell_fill(price, cfg["costs"])
        ret = exit_px * (1 - fee) / (sh[1] * (1 + fee)) - 1
        if sh[4] and sh[5] is not None:                          # half was 'sold' earlier at the target
            frac = R.profit_rules(cfg, getattr(self, "_params", None)).get("fraction", 0.5) or 0.5
            ret = frac * sh[5] + (1 - frac) * ret
        with self.store.conn() as c:
            c.execute("UPDATE shadow SET exit_ts=?, exit_price=?, exit_reason=?, ret=? WHERE id=?",
                      (now_ms(), exit_px, reason, ret, sh[0]))
        self.store.event("info", name, f"👻 Shadow trade closed ({reason}): would have made {ret:+.2%}")

    def _shadow_manage(self, s, sh, price, atr_value, cfg):
        sid, entry, stop, high, part_done, _ = sh
        pr = R.profit_rules(cfg, self._params)
        fee = cfg["costs"]["fee_rate"]
        if price <= stop:
            self._shadow_close(s["name"], price, "trailing stop" if stop > entry else "safety stop", cfg)
            return
        high = max(high or entry, price)
        new_stop = R.profit_stop(entry, high, stop, atr_value, pr, fee)
        tp, frac = pr.get("take_profit"), pr.get("fraction", 0.0)
        with self.store.conn() as c:
            c.execute("UPDATE shadow SET high=?, stop=? WHERE id=?", (high, new_stop, sid))
        if price <= new_stop:
            self._shadow_close(s["name"], price, "trailing stop", cfg)
        elif tp and frac > 0 and not part_done and price >= entry * (1 + tp):
            if frac >= 1:
                self._shadow_close(s["name"], price, "take-profit", cfg)
            else:
                part = R.sell_fill(price, cfg["costs"]) * (1 - fee) / (entry * (1 + fee)) - 1
                with self.store.conn() as c:
                    c.execute("UPDATE shadow SET part_done=1, part_ret=? WHERE id=?", (part, sid))

    # -- portfolio-wide risk ----------------------------------------------------
    def _book(self):
        return self.store.query("SELECT strategy, symbol, cash, qty, day_start_equity, halted FROM portfolio")

    def _portfolio_veto(self, name, sym, now):
        risk, book = self.cfg["risk"], self._book()
        # 📅 scheduled big news (earnings, Fed, CPI...)
        ev = events.entry_block(self.store, self.cfg, sym, now)
        if ev:
            return ev
        # 🔗 too many open trades that move together with this one (across both markets)
        others = book[(book.qty > 0) & (book.strategy != name)].symbol.tolist()
        corr = correlation.entry_block(self.store, self.cfg, sym, others)
        if corr:
            return corr
        stock = stocks_mod.is_stock(sym)
        book = book[book.symbol.map(stocks_mod.is_stock) == stock]      # limits apply per market
        open_ = book[(book.qty > 0) & (book.strategy != name)]   # exclude self (state not saved yet)
        if len(open_) >= risk.get("max_open_positions", 99):
            return f"portfolio already has {len(open_)} open trades (max {risk['max_open_positions']})"
        # comparison twins (e.g. exp_fear_bounce_btc vs exp_fear_bounce_btc_hold) may hold the same coin
        # ...and an hourly strategy may hold a stock that a daily strategy also holds (different timeframes)
        twin = open_.strategy.map(lambda o: o.startswith(name) or name.startswith(o)
                                  or o.endswith("_1h") != name.endswith("_1h")).astype(bool)
        same = open_[(open_.symbol == sym) & ~twin]
        if len(same) >= risk.get("max_positions_per_coin", 99):
            other = same.strategy.iloc[0]
            return f"{other} already holds {sym} (one strategy per coin)"
        live = book[book.halted != RETIRED]
        if len(live):
            eq = sum(r.cash + r.qty * self._price(r.symbol, 0) for r in live.itertuples())
            start = live.day_start_equity.sum()
            if start > 0 and eq < start * (1 - risk.get("portfolio_daily_loss_limit", 1)):
                return "whole portfolio hit its daily loss limit"
        if stock and sym not in (self.cfg.get("stocks", {}).get("inverse") or []):
            g = self.cfg.get("stocks", {}).get("spy_crash_guard")
            spy = self.store.candles(stocks_mod.EXCHANGE, "SPY", "1d", limit=3)
            px = self._price("SPY", 0)
            if g and len(spy) >= 2 and px and px < spy.close.iloc[-2] * (1 - g):
                return f"S&P 500 crash guard: SPY down {1 - px / spy.close.iloc[-2]:.1%} today"
            return None
        guard = risk.get("btc_crash_guard")
        if guard:
            btc = self.store.candles(self.cfg["exchange"], "BTC/USDT", "1h", limit=25)
            if len(btc) >= 25 and btc.close.iloc[-1] < btc.close.iloc[0] * (1 - guard):
                return f"BTC crash guard: BTC down {1 - btc.close.iloc[-1] / btc.close.iloc[0]:.1%} in 24h"
        return None

    # -- trading ----------------------------------------------------------------
    def _buy(self, p, price, atr_value, cfg):
        fee = cfg["costs"]["fee_rate"]
        fill = R.buy_fill(price, cfg["costs"])
        qty, stop = R.position_size(p["cash"], fill, atr_value, cfg["risk"])
        if qty <= 0:
            return
        qty = min(qty, p["cash"] / (fill * (1 + fee)))
        fee_amt = qty * fill * fee
        p["cash"] -= qty * fill + fee_amt
        p.update(qty=qty, entry_price=fill, stop=stop, high_price=fill, partial_done=0)
        pr = R.profit_rules(cfg, self._params)
        share = {"half": "half", "full": "all"}.get(pr.get("mode"), "")
        extra = (f" · sells {share} at {_px(fill * (1 + pr['take_profit']))} (+{pr['take_profit']:.0%})"
                 if pr.get("fraction") and pr.get("take_profit") else "")
        if pr.get("breakeven_at"):
            extra += f" · no-loss stop from +{pr['breakeven_at']:.0%}"
        self._fill(p, "buy", qty, fill, fee_amt, f"signal, safety stop {_px(stop)}{extra}")

    def _sell(self, p, price, reason, cfg):
        fill = R.sell_fill(price, cfg["costs"])
        proceeds = p["qty"] * fill
        fee_amt = proceeds * cfg["costs"]["fee_rate"]
        p["cash"] += proceeds - fee_amt
        self._fill(p, "sell", p["qty"], fill, fee_amt, reason)
        p.update(qty=0.0, entry_price=0.0, stop=0.0, high_price=0.0, partial_done=0)
        self._passed_guard(p)

    def _passed_guard(self, p):
        """Give-back limit: a passed strategy that hands back too much of its profit (finished trades)
        moves off the money side to 'on watch' until the Lab passes it again. Its result so far stays counted."""
        g = dict(self.cfg.get("passed_guard") or {})
        if not g.get("enabled", True):
            return
        g["start_cash"] = float(self.cfg["paper"]["starting_cash"])
        why = self.lanes.trade_closed(p["strategy"], p["cash"], g)
        if not why:
            return
        demoted = json.loads(self.store.control("passed_demoted", "{}") or "{}")
        demoted[p["strategy"]] = now_ms()
        self.store.set_control("passed_demoted", json.dumps(demoted))
        self.lanes.update(p["strategy"], "watch", p["cash"])
        msg = (f"📉 {p['strategy']} moved off the money side: {why}. Its result so far stays counted; "
               f"it keeps trading in the testing area and returns if it passes the Lab again.")
        self.store.event("risk", p["strategy"], msg)
        alerts.send(msg)

    def _sell_part(self, p, price, share, reason, cfg):
        """Sell part of the position (profit-taking); the rest stays open with the same entry price."""
        fill = R.sell_fill(price, cfg["costs"])
        q = p["qty"] * share
        proceeds = q * fill
        fee_amt = proceeds * cfg["costs"]["fee_rate"]
        p["cash"] += proceeds - fee_amt
        self._fill(p, "sell", q, fill, fee_amt, reason)
        p["qty"] -= q
        p["partial_done"] = 1

    def step(self, s, now=None):
        now = now or now_ms()
        self._ensure(s)
        self._params = s.get("params", {})
        p = self._load(s["name"])
        sym, tf = s["symbol"], s.get("timeframe", "1h")
        ex, stock = stocks_mod.exchange_for(self.cfg, sym), stocks_mod.is_stock(sym)
        cfg = cfg_for(self.cfg, self.store, sym)
        df = (stocks_mod.load_stock(self.store, self.cfg, sym, limit=HISTORY_BARS + 1, tf=tf) if stock
              else load_features(self.store, self.cfg, sym, tf, limit=HISTORY_BARS + 1))
        if df.empty:
            return
        df = df[df["ts"] + TF_MS[tf] <= now]                       # closed bars only
        if len(df) < 50:
            return
        # SAFETY: never trade on out-of-date prices (e.g. while history is still downloading).
        # Candles stale -> no new signals. No fresh live price either -> do nothing at all.
        # (Daily stock candles: allow for weekends and holidays.)
        stale_after = 5 * TF_MS[tf] if tf == "1d" else 2 * TF_MS[tf]
        candles_stale = now - (int(df["ts"].iloc[-1]) + TF_MS[tf]) > stale_after
        tick = self.store.ticker(ex, sym)
        tick_fresh = bool(tick and tick[1] and 0 <= now - tick[0] < (300_000 if stock else 120_000))
        if candles_stale and not tick_fresh:
            return
        price = tick[1] if tick_fresh else float(df["close"].iloc[-1])
        self.lanes.update(s["name"], s.get("status") or "pinned", p["cash"] + p["qty"] * price, now)
        # Stocks only trade while the US market is open; otherwise just keep the balance up to date
        if stock and not self.market_is_open():
            with self.store.conn() as c:
                c.execute("INSERT OR REPLACE INTO equity VALUES(?,?,?)",
                          (now // 60_000 * 60_000, s["name"], p["cash"] + p["qty"] * price))
            return

        equity = p["cash"] + p["qty"] * price
        day = _utc_day(now)
        if p["day"] != day:
            p["day"], p["day_start_equity"] = day, equity
        p["peak_equity"] = max(p["peak_equity"], equity)
        killed = self.store.control("kill_switch", "0") == "1"

        # shadow trade: same exits as a real trade (safety stop, break-even, part sold at target, trailing)
        sh = self._shadow_open(s["name"])
        if sh:
            self._shadow_manage(s, sh, price, float(atr(df).iloc[-1]), cfg)

        # 1) hard exits
        earn = events.exit_before_earnings(self.store, self.cfg, sym, now) if stock and p["qty"] > 0 else None
        if p["qty"] > 0 and killed:
            self._sell(p, price, "KILL SWITCH", cfg)
        elif earn:
            self._sell(p, price, earn, cfg)
        elif (p["qty"] > 0 and events.step_aside_applies(self.cfg, s["strategy"], sym)
              and (ev := events.upcoming_macro(self.store, self.cfg, now)) and self._stepped.get(s["name"]) != ev[0]):
            # only when big news is actually coming up (otherwise fall through to the stop/profit checks below)
            self._stepped[s["name"]] = ev[0]
            sa = self.cfg["events"]["step_aside"]
            fee = cfg["costs"]["fee_rate"]
            if price > p["entry_price"] * (1 + 2 * fee) and sa.get("in_profit", "tighten") == "tighten":
                new_stop = max(p["stop"], p["entry_price"] * (1 + 2 * fee), price * (1 - sa.get("tighten_pct", 0.01)))
                p["stop"] = new_stop
                msg = f"📅 {ev[1]} soon: {s['name']} is in profit, so its stop moved up to {_px(new_stop)} to lock it in"
                self.store.event("risk", s["name"], msg)
                alerts.send(msg)
            else:
                self._sell(p, price, f"📅 stepping aside before {ev[1]}", cfg)
        elif p["qty"] > 0 and price <= p["stop"]:
            fee = cfg["costs"]["fee_rate"]
            if p["stop"] > p["entry_price"] * (1 + 2 * fee) * 1.0001:
                why = "🔒 trailing stop hit (profit locked in)"
            elif p["stop"] >= p["entry_price"]:
                why = "🛡️ break-even stop hit (no loss)"
            else:
                why = "stop-loss hit"
            locked = p["stop"] >= p["entry_price"]
            self._sell(p, price, why, cfg)
            if locked:
                p["wait_reset"] = 1      # don't jump straight back in: wait for a fresh buy signal
        elif p["qty"] > 0:
            # 1b) lock in wins: break-even stop, part sold at the target, trailing stop on the rest
            pr = R.profit_rules(cfg, self._params)
            fee = cfg["costs"]["fee_rate"]
            entry, old = p["entry_price"], p["stop"]
            be_level = entry * (1 + 2 * fee)
            p["high_price"] = max(p.get("high_price") or 0.0, price, entry)
            new_stop = R.profit_stop(entry, p["high_price"], old, float(atr(df).iloc[-1]), pr, fee)
            if new_stop > old:
                if old < entry <= new_stop <= be_level * 1.0001:
                    msg = f"🛡️ {s['name']} is up {p['high_price'] / entry - 1:+.1%}: stop moved to break-even, this trade can't lose now"
                elif old <= be_level * 1.0001 < new_stop:
                    msg = (f"🔒 {s['name']} trailing stop started at {_px(new_stop)} "
                           f"(locks in {new_stop / entry - 1:+.1%}); it follows the price up")
                else:
                    msg = None
                if msg:
                    self.store.event("risk", s["name"], msg)
                    alerts.send(msg)
            p["stop"] = new_stop
            tp, frac = pr.get("take_profit"), pr.get("fraction", 0.0)
            if price <= p["stop"]:
                self._sell(p, price, "🔒 trailing stop hit (profit locked in)", cfg)
                p["wait_reset"] = 1
            elif tp and frac > 0 and not p.get("partial_done") and price >= entry * (1 + tp):
                if frac >= 1:
                    self._sell(p, price, f"🎯 take-profit: up {price / entry - 1:+.1%} (target +{tp:.0%})", cfg)
                    p["wait_reset"] = 1  # don't jump straight back in: wait for a fresh buy signal
                else:
                    self._sell_part(p, price, frac, f"🎯 took profit on {frac:.0%}: up {price / entry - 1:+.1%}. "
                                                    f"The rest rides a trailing stop (now {_px(p['stop'])})", cfg)
        if p["halted"] == ACTIVE and R.drawdown_breached(p["cash"] + p["qty"] * price, p["peak_equity"], cfg["risk"]):
            if p["qty"] > 0:
                self._sell(p, price, "max drawdown - strategy halted", cfg)
            p["halted"] = HALTED
            self.store.event("risk", s["name"], "Max drawdown breached: strategy halted until you reset it")
            alerts.send(f"⚠️ {s['name']} halted: lost 15% from its peak")

        # 2) new closed bar -> evaluate the strategy
        last_ts = int(df["ts"].iloc[-1])
        if last_ts > (p["last_bar_ts"] or 0) and not candles_stale:
            target = int(make_target(s["strategy"], df, s.get("params", {})).iloc[-1])
            a = float(atr(df).iloc[-1])
            with self.store.conn() as c:
                c.execute("INSERT INTO signals(ts,strategy,symbol,signal,price,detail) VALUES(?,?,?,?,?,?)",
                          (last_ts, s["name"], sym, target, price, json.dumps({"atr": round(a, 6)})))
            if target == 0:
                self._shadow_close(s["name"], price, "exit signal", cfg)
            if target == 0:
                p["wait_reset"] = 0
            if p["qty"] > 0 and target == 0:
                self._sell(p, price, "strategy exit signal", cfg)
            elif p["qty"] == 0 and target == 1 and p.get("wait_reset"):
                pass                     # took profit on this signal already; wait for it to reset
            elif p["qty"] == 0 and target == 1:
                blocked = (killed and "kill switch is on") or (p["halted"] and "strategy is halted") or \
                    (R.daily_loss_breached(p["cash"], p["day_start_equity"], cfg["risk"]) and "strategy daily loss limit") or \
                    self._portfolio_veto(s["name"], sym, now)
                if blocked:
                    if self._blocked.get(s["name"]) != blocked:     # log once per reason, not every hour
                        self.store.event("risk", s["name"], f"{s['name']} wanted to buy {sym} but was blocked: {blocked}")
                    self._blocked[s["name"]] = blocked
                    if not (killed or p["halted"]):
                        self._shadow_start(s, price, a, cfg, blocked)
                else:
                    self._blocked.pop(s["name"], None)
                    self._shadow_close(s["name"], price, "real trade took over", cfg)
                    self._buy(p, price, a, cfg)
            elif target == 0:
                self._blocked.pop(s["name"], None)
            p["last_bar_ts"] = last_ts

        equity = p["cash"] + p["qty"] * price
        with self.store.conn() as c:
            c.execute("INSERT OR REPLACE INTO equity VALUES(?,?,?)", (now // 60_000 * 60_000, s["name"], equity))
        self._save(p)

    def retire_dropped(self, live_names):
        """Close out and retire strategies the Lab no longer selects."""
        book = self.store.query("SELECT strategy FROM portfolio WHERE halted != ?", (RETIRED,))
        for name in set(book.strategy) - set(live_names):
            p = self._load(name)
            if p["qty"] > 0 and stocks_mod.is_stock(p["symbol"]) and not self.market_is_open():
                continue                      # sell when the stock market reopens
            if p["qty"] > 0:
                stock = stocks_mod.is_stock(p["symbol"])
                df = self.store.candles(stocks_mod.exchange_for(self.cfg, p["symbol"]), p["symbol"], "1d" if stock else "1h", limit=2)
                px = self._price(p["symbol"], float(df.close.iloc[-1]) if len(df) else p["entry_price"])
                self._sell(p, px, "retired by the Strategy Lab", cfg_for(self.cfg, self.store, p["symbol"]))
            p["halted"] = RETIRED
            self._save(p)
            if self._shadow_open(name):                    # don't leave a shadow trade open forever
                t = self.store.ticker(stocks_mod.exchange_for(self.cfg, p["symbol"]), p["symbol"])
                sh = self._shadow_open(name)
                self._params = {}
                self._shadow_close(name, t[1] if t else sh[1], "strategy retired", self.cfg)
            self.lanes.close(name, p["cash"] + p["qty"] * (p["entry_price"] or 0))   # lock in its result
            self.store.event("info", name, "Retired: no longer selected by the Strategy Lab")

    def cleanup_known_glitches(self):
        """One-off: remove the 3 Dec startup glitch (trend_btc 'bought' BTC at a 2-year-old price
        while history was still downloading). Only touches that exact record."""
        with self.store.conn() as c:
            bad = c.execute("SELECT COUNT(*) FROM fills WHERE strategy='trend_btc' AND side='buy' "
                            "AND price BETWEEN 89613 AND 89615").fetchone()[0]
            if bad:
                for t in ("portfolio", "fills", "equity", "signals", "shadow"):
                    c.execute(f"DELETE FROM {t} WHERE strategy='trend_btc'")
        if bad:
            self.store.event("info", "paper", "Removed the 3 Dec startup glitch (trend_btc, -$1,315) from the books")

    def run_forever(self):
        self.store.event("info", "paper", "Paper trader started")
        try:
            self.cleanup_known_glitches()
        except Exception as e:
            self.store.event("warn", "paper", f"glitch cleanup: {e}"[:200])
        while True:
            strats = self.strategies()
            try:
                self.retire_dropped([s["name"] for s in strats])
            except Exception as e:
                self.store.event("error", "paper", f"retire: {type(e).__name__}: {e}"[:500])
            for s in strats:
                try:
                    self.step(s)
                except Exception as e:
                    self.store.event("error", s["name"], f"{type(e).__name__}: {e}"[:500])
            try:
                maybe_send_daily(self.store, self.cfg)
            except Exception as e:
                self.store.event("warn", "alerts", f"Daily summary failed: {type(e).__name__}: {e}"[:300])
            self.store.heartbeat("paper", {"strategies": len(strats)})
            time.sleep(self.cfg["paper"]["poll_seconds"])

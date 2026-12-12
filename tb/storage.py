"""The system's own storage: one SQLite database (WAL mode, so the dashboard
can read while the recorder and paper trader write)."""
import json
import sqlite3
import time
from contextlib import contextmanager

import pandas as pd

SCHEMA = """
CREATE TABLE IF NOT EXISTS candles(
  exchange TEXT, symbol TEXT, timeframe TEXT, ts INTEGER,
  open REAL, high REAL, low REAL, close REAL, volume REAL,
  PRIMARY KEY(exchange, symbol, timeframe, ts));
CREATE TABLE IF NOT EXISTS tickers(
  exchange TEXT, symbol TEXT, ts INTEGER, last REAL, bid REAL, ask REAL,
  PRIMARY KEY(exchange, symbol));
CREATE TABLE IF NOT EXISTS signals(
  id INTEGER PRIMARY KEY, ts INTEGER, strategy TEXT, symbol TEXT,
  signal INTEGER, price REAL, detail TEXT);
CREATE TABLE IF NOT EXISTS fills(
  id INTEGER PRIMARY KEY, ts INTEGER, strategy TEXT, symbol TEXT, side TEXT,
  qty REAL, price REAL, fee REAL, reason TEXT, mode TEXT DEFAULT 'paper');
CREATE TABLE IF NOT EXISTS portfolio(
  strategy TEXT PRIMARY KEY, symbol TEXT, cash REAL, qty REAL,
  entry_price REAL, stop REAL, peak_equity REAL, day TEXT, day_start_equity REAL,
  halted INTEGER DEFAULT 0, last_bar_ts INTEGER, updated INTEGER);
CREATE TABLE IF NOT EXISTS equity(
  ts INTEGER, strategy TEXT, equity REAL, PRIMARY KEY(ts, strategy));
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY, ts INTEGER, level TEXT, source TEXT, message TEXT);
CREATE TABLE IF NOT EXISTS controls(key TEXT PRIMARY KEY, value TEXT, updated INTEGER);
CREATE TABLE IF NOT EXISTS heartbeats(service TEXT PRIMARY KEY, ts INTEGER, info TEXT);
CREATE TABLE IF NOT EXISTS universe(
  symbol TEXT PRIMARY KEY, rank INTEGER, quote_volume REAL, slippage_bps REAL,
  active INTEGER, updated INTEGER);
CREATE TABLE IF NOT EXISTS metrics(
  symbol TEXT, name TEXT, ts INTEGER, value REAL, PRIMARY KEY(symbol, name, ts));
CREATE TABLE IF NOT EXISTS news(
  id TEXT PRIMARY KEY, ts INTEGER, source TEXT, title TEXT, link TEXT,
  score INTEGER, tags TEXT, coins TEXT, alerted INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS shadow(
  id INTEGER PRIMARY KEY, strategy TEXT, symbol TEXT, entry_ts INTEGER, entry_price REAL, stop REAL,
  blocked_by TEXT, exit_ts INTEGER, exit_price REAL, exit_reason TEXT, ret REAL);
CREATE TABLE IF NOT EXISTS funding(
  exchange TEXT, symbol TEXT, ts INTEGER, rate REAL, PRIMARY KEY(exchange, symbol, ts));
"""


def now_ms() -> int:
    return int(time.time() * 1000)


class Store:
    def __init__(self, path: str):
        self.path = path
        with self.conn() as c:
            c.executescript(SCHEMA)
            # fast per-strategy lookups (report, scoreboard, auditor got slow as history grew)
            c.execute("CREATE INDEX IF NOT EXISTS idx_equity_strategy_ts ON equity(strategy, ts)")
            cols = {r[1] for r in c.execute("PRAGMA table_info(portfolio)")}
            for col, typ in (("high_price", "REAL DEFAULT 0"), ("wait_reset", "INTEGER DEFAULT 0"),
                             ("partial_done", "INTEGER DEFAULT 0")):
                if col not in cols:                       # added for profit-taking (Dec 2026)
                    c.execute(f"ALTER TABLE portfolio ADD COLUMN {col} {typ}")
            fcols = {r[1] for r in c.execute("PRAGMA table_info(fills)")}
            if "regime" not in fcols:                     # market condition when the trade was entered
                c.execute("ALTER TABLE fills ADD COLUMN regime TEXT")
            scols = {r[1] for r in c.execute("PRAGMA table_info(shadow)")}
            for col, typ in (("high", "REAL DEFAULT 0"), ("part_done", "INTEGER DEFAULT 0"), ("part_ret", "REAL"),
                             ("kind", "TEXT DEFAULT 'rule'")):
                if col not in scols:                      # shadow trades use the same profit rules (Dec 2026)
                    c.execute(f"ALTER TABLE shadow ADD COLUMN {col} {typ}")

    @contextmanager
    def conn(self):
        c = sqlite3.connect(self.path, timeout=30)
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        try:
            yield c
            c.commit()
        finally:
            c.close()

    # ---- market data -------------------------------------------------
    def upsert_candles(self, exchange, symbol, tf, rows):
        if not rows:
            return 0
        with self.conn() as c:
            c.executemany(
                "INSERT OR REPLACE INTO candles VALUES(?,?,?,?,?,?,?,?,?)",
                [(exchange, symbol, tf, int(r[0]), *map(float, r[1:6])) for r in rows])
        return len(rows)

    def last_candle_ts(self, exchange, symbol, tf):
        with self.conn() as c:
            r = c.execute("SELECT MAX(ts) FROM candles WHERE exchange=? AND symbol=? AND timeframe=?",
                          (exchange, symbol, tf)).fetchone()
        return r[0]

    def candles(self, exchange, symbol, tf, since_ms=None, limit=None) -> pd.DataFrame:
        q = "SELECT ts,open,high,low,close,volume FROM candles WHERE exchange=? AND symbol=? AND timeframe=?"
        args = [exchange, symbol, tf]
        if since_ms is not None:
            q += " AND ts>=?"
            args.append(int(since_ms))
        if limit:
            q = f"SELECT * FROM ({q} ORDER BY ts DESC LIMIT {int(limit)}) ORDER BY ts"
        else:
            q += " ORDER BY ts"
        with self.conn() as c:
            df = pd.read_sql_query(q, c, params=args)
        df["time"] = pd.to_datetime(df["ts"], unit="ms", utc=True)
        return df.set_index("time")

    def set_ticker(self, exchange, symbol, last, bid=None, ask=None):
        with self.conn() as c:
            c.execute("INSERT OR REPLACE INTO tickers VALUES(?,?,?,?,?,?)",
                      (exchange, symbol, now_ms(), last, bid, ask))

    def ticker(self, exchange, symbol):
        with self.conn() as c:
            return c.execute("SELECT ts,last,bid,ask FROM tickers WHERE exchange=? AND symbol=?",
                             (exchange, symbol)).fetchone()

    # ---- logging -----------------------------------------------------
    def event(self, level, source, message):
        with self.conn() as c:
            c.execute("INSERT INTO events(ts,level,source,message) VALUES(?,?,?,?)",
                      (now_ms(), level, source, message))

    def heartbeat(self, service, info=None):
        with self.conn() as c:
            c.execute("INSERT OR REPLACE INTO heartbeats VALUES(?,?,?)",
                      (service, now_ms(), json.dumps(info or {})))

    # ---- controls (kill switch etc.) ----------------------------------
    def set_control(self, key, value):
        with self.conn() as c:
            c.execute("INSERT OR REPLACE INTO controls VALUES(?,?,?)", (key, str(value), now_ms()))

    def control(self, key, default=None):
        with self.conn() as c:
            r = c.execute("SELECT value FROM controls WHERE key=?", (key,)).fetchone()
        return r[0] if r else default

    # ---- coin universe ---------------------------------------------------
    def set_universe(self, rows):
        """rows: list of dicts(symbol, rank, quote_volume, slippage_bps)."""
        with self.conn() as c:
            c.execute("UPDATE universe SET active=0")
            c.executemany("INSERT OR REPLACE INTO universe VALUES(?,?,?,?,1,?)",
                          [(r["symbol"], r["rank"], r["quote_volume"], r["slippage_bps"], now_ms()) for r in rows])

    def universe(self, active_only=True) -> list[dict]:
        with self.conn() as c:
            c.row_factory = lambda cur, row: {d[0]: v for d, v in zip(cur.description, row)}
            q = "SELECT * FROM universe" + (" WHERE active=1" if active_only else "") + " ORDER BY rank"
            return c.execute(q).fetchall()

    def universe_age_days(self) -> float:
        with self.conn() as c:
            r = c.execute("SELECT MAX(updated) FROM universe WHERE active=1").fetchone()
        return (now_ms() - r[0]) / 86_400_000 if r and r[0] else float("inf")

    # ---- funding rates (perpetual futures; free crowd-positioning data) --
    def upsert_funding(self, exchange, symbol, rows):
        with self.conn() as c:
            c.executemany("INSERT OR REPLACE INTO funding VALUES(?,?,?,?)",
                          [(exchange, symbol, int(ts), float(rate)) for ts, rate in rows])

    def last_funding_ts(self, exchange, symbol):
        with self.conn() as c:
            return c.execute("SELECT MAX(ts) FROM funding WHERE exchange=? AND symbol=?",
                             (exchange, symbol)).fetchone()[0]

    def candles_with_funding(self, exchange, symbol, tf, limit=None) -> pd.DataFrame:
        """Candles plus a 'funding' column (latest known rate at each bar; NaN if none)."""
        df = self.candles(exchange, symbol, tf, limit=limit)
        f = self.query("SELECT ts, rate FROM funding WHERE exchange=? AND symbol=? ORDER BY ts", (exchange, symbol))
        if df.empty or f.empty:
            df["funding"] = float("nan")
            return df
        m = pd.merge_asof(df[["ts"]].reset_index(), f.rename(columns={"rate": "funding"}), on="ts", direction="backward")
        df["funding"] = m["funding"].to_numpy()
        return df

    # ---- generic time-series metrics (fear & greed, top-trader ratios, ...) --
    def upsert_metric(self, symbol, name, rows):
        with self.conn() as c:
            c.executemany("INSERT OR REPLACE INTO metrics VALUES(?,?,?,?)",
                          [(symbol, name, int(ts), float(v)) for ts, v in rows])

    def metric(self, symbol, name, since_ms=0) -> pd.DataFrame:
        return self.query("SELECT ts, value FROM metrics WHERE symbol=? AND name=? AND ts>=? ORDER BY ts",
                          (symbol, name, int(since_ms)))

    def query(self, sql, params=()) -> pd.DataFrame:
        with self.conn() as c:
            return pd.read_sql_query(sql, c, params=params)

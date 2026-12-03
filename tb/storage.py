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
"""


def now_ms() -> int:
    return int(time.time() * 1000)


class Store:
    def __init__(self, path: str):
        self.path = path
        with self.conn() as c:
            c.executescript(SCHEMA)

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

    def query(self, sql, params=()) -> pd.DataFrame:
        with self.conn() as c:
            return pd.read_sql_query(sql, c, params=params)

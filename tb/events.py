"""Event Calendar bot. Knows when big scheduled news is coming and keeps the bots out of the way.

  * Earnings (US stocks): no new buys in the ~1.5 days before a company reports, and positions
    are sold during the session before the report so we never hold through the overnight gap.
  * Big US economic news (Fed decisions, inflation/CPI, jobs report...): no new buys in either
    market from 2 hours before to 1 hour after.
Public data: Nasdaq's earnings calendar and the Forex Factory economic calendar feed."""
import time
from datetime import datetime, timedelta, timezone

import requests

from .storage import Store, now_ms

HOUR = 3_600_000
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Safari/605.1.15",
      "Accept": "application/json, text/plain, */*"}
FF_FEEDS = ["https://nfs.faireconomy.media/ff_calendar_thisweek.json",
            "https://nfs.faireconomy.media/ff_calendar_nextweek.json"]
SCHEMA = """CREATE TABLE IF NOT EXISTS calendar(
  id TEXT PRIMARY KEY, ts INTEGER, kind TEXT, symbol TEXT, title TEXT, impact TEXT, detail TEXT, updated INTEGER)"""


def _ensure(store: Store):
    with store.conn() as c:
        c.execute(SCHEMA)


def _ec(cfg):
    return cfg.get("events", {})


# ------------------------------------------------------------------ fetching
def update_earnings(store: Store, cfg):
    """Next ~3 weeks of earnings dates for the stocks we follow."""
    from .stocks import symbols
    ours = set(symbols(cfg))
    if not ours:
        return 0
    _ensure(store)
    found = []
    today = datetime.now(timezone.utc).date()
    for d in range(_ec(cfg).get("earnings_days_ahead", 21)):
        day = today + timedelta(days=d)
        if day.weekday() >= 5:
            continue
        r = requests.get("https://api.nasdaq.com/api/calendar/earnings", params={"date": day.isoformat()},
                         headers=UA, timeout=20)
        r.raise_for_status()
        rows = ((r.json().get("data") or {}).get("rows")) or []
        for row in rows:
            sym = (row.get("symbol") or "").upper()
            if sym not in ours:
                continue
            when = row.get("time", "")
            # pre-market reports hit before the 9:30 ET open; after-hours after the 4pm ET close
            hour_utc = 12 if "pre" in when else 21
            ts = int(datetime(day.year, day.month, day.day, hour_utc, tzinfo=timezone.utc).timestamp() * 1000)
            label = "before the open" if "pre" in when else "after the close" if "after" in when else "time not announced"
            found.append((f"earn_{sym}_{day}", ts, "earnings", sym, f"{sym} earnings", "high", label, now_ms()))
        time.sleep(0.4)
    # full fetch succeeded -> replace future earnings (handles companies moving their dates)
    with store.conn() as c:
        c.execute("DELETE FROM calendar WHERE kind='earnings' AND ts >= ?", (now_ms() - 6 * HOUR,))
        c.executemany("INSERT OR REPLACE INTO calendar VALUES(?,?,?,?,?,?,?,?)", found)
    return len(found)


def update_macro(store: Store, cfg):
    """High-impact US economic events for this week and next."""
    _ensure(store)
    n = 0
    for url in FF_FEEDS:
        try:
            r = requests.get(url, headers=UA, timeout=20)
            if r.status_code == 404:
                continue
            r.raise_for_status()
            items = r.json()
        except (requests.RequestException, ValueError):
            continue
        for e in items:
            if e.get("country") != "USD" or e.get("impact") != "High":
                continue
            ts = int(datetime.fromisoformat(e["date"]).timestamp() * 1000)
            title = e.get("title", "US news")
            with store.conn() as c:
                c.execute("INSERT OR REPLACE INTO calendar VALUES(?,?,?,?,?,?,?,?)",
                          (f"macro_{title}_{ts}", ts, "macro", "", title, "high",
                           f"forecast {e.get('forecast') or '-'}, previous {e.get('previous') or '-'}", now_ms()))
            n += 1
    return n


def upcoming(store: Store, hours=24 * 14, kinds=("earnings", "macro")):
    _ensure(store)
    q = "SELECT ts, kind, symbol, title, detail FROM calendar WHERE ts >= ? AND ts <= ? AND kind IN (%s) ORDER BY ts" \
        % ",".join("?" * len(kinds))
    return store.query(q, (now_ms() - 2 * HOUR, now_ms() + hours * HOUR, *kinds))


# ------------------------------------------------------------------ rules
def _nz(ts):
    from zoneinfo import ZoneInfo
    return datetime.fromtimestamp(ts / 1000, ZoneInfo("Pacific/Auckland")).strftime("%a %-I:%M%p NZT")


def entry_block(store: Store, cfg, symbol, now=None):
    """Reason to block a NEW buy because of a scheduled event, or None."""
    ec = _ec(cfg)
    if not ec.get("enabled", True):
        return None
    now = now or now_ms()
    _ensure(store)
    before, after = ec.get("macro_block_before_h", 2) * HOUR, ec.get("macro_block_after_h", 1) * HOUR
    with store.conn() as c:
        m = c.execute("SELECT ts, title FROM calendar WHERE kind='macro' AND ts BETWEEN ? AND ? ORDER BY ts LIMIT 1",
                      (now - after, now + before)).fetchone()
        if m:
            return f"📅 big US news ({m[1]}, {_nz(m[0])}): no new trades around it"
        if "/" not in symbol:
            e = c.execute("SELECT ts, detail FROM calendar WHERE kind='earnings' AND symbol=? AND ts BETWEEN ? AND ?",
                          (symbol, now - 6 * HOUR, now + ec.get("earnings_block_h", 36) * HOUR)).fetchone()
            if e:
                return f"📅 {symbol} reports earnings {_nz(e[0])} ({e[1]}): not buying into it"
    return None


def upcoming_macro(store: Store, cfg, now=None):
    """The next big US release within the step-aside window, as (ts, title), or None."""
    sa = _ec(cfg).get("step_aside", {})
    if not _ec(cfg).get("enabled", True) or not sa.get("enabled", True):
        return None
    now = now or now_ms()
    _ensure(store)
    with store.conn() as c:
        return c.execute("SELECT ts, title FROM calendar WHERE kind='macro' AND ts BETWEEN ? AND ? ORDER BY ts LIMIT 1",
                         (now, now + sa.get("minutes_before", 60) * 60_000)).fetchone()


def step_aside_applies(cfg, strategy_kind, symbol):
    sa = _ec(cfg).get("step_aside", {})
    market = "stocks" if "/" not in symbol else "crypto"
    return strategy_kind in sa.get("strategies", []) and market in sa.get("markets", ["crypto"])


def exit_before_earnings(store: Store, cfg, symbol, now=None):
    """For a stock we HOLD: reason to sell now (earnings before the next session), or None."""
    ec = _ec(cfg)
    if "/" in symbol or not ec.get("enabled", True) or ec.get("hold_through_earnings", False):
        return None
    now = now or now_ms()
    _ensure(store)
    with store.conn() as c:
        e = c.execute("SELECT ts, detail FROM calendar WHERE kind='earnings' AND symbol=? AND ts BETWEEN ? AND ?",
                      (symbol, now, now + ec.get("earnings_exit_h", 20) * HOUR)).fetchone()
    return f"📅 earnings {_nz(e[0])} ({e[1]}): selling before the report" if e else None

"""The intel team. Everything here uses PUBLIC data only.

  Market Mood Watcher  - Crypto Fear & Greed index (daily, history back to 2018) + market breadth
  Smart Money Tracker  - Binance futures positioning: what the TOP traders hold vs everyone else,
                         open interest, aggressive buying vs selling (last ~30 days, recorded forward)
  News & Gov Watcher   - headlines from major crypto news sites, scored for sentiment and tagged
                         for government / regulation / hacks; big ones go to Telegram
"""
import hashlib
import re
import time

import requests

from . import alerts
from .storage import Store, now_ms

# ---------------------------------------------------------------- Market Mood
FNG_URL = "https://api.alternative.me/fng/?limit={n}&format=json"


def update_fear_greed(store: Store):
    last = store.metric("MARKET", "fng")
    n = 0 if last.empty else 10          # first run: full history (limit=0)
    data = requests.get(FNG_URL.format(n=n), timeout=20).json()["data"]
    rows = [(int(d["timestamp"]) * 1000, int(d["value"])) for d in data]
    store.upsert_metric("MARKET", "fng", rows)
    return rows


def fng_label(v):
    return ("Extreme fear" if v <= 24 else "Fear" if v <= 44 else "Neutral" if v <= 55
            else "Greed" if v <= 74 else "Extreme greed")


def market_breadth(store: Store, cfg) -> dict:
    """Share of followed coins above their 200-hour average (a 'how healthy is the whole market' gauge)."""
    from .indicators import sma
    up = total = 0
    for u in store.universe():
        df = store.candles(cfg["exchange"], u["symbol"], "1h", limit=220)
        if len(df) >= 200:
            total += 1
            up += int(df.close.iloc[-1] > sma(df.close, 200).iloc[-1])
    return {"up": up, "total": total, "pct": up / total if total else None}


def mood(store: Store, cfg) -> dict:
    f = store.metric("MARKET", "fng", now_ms() - 40 * 86_400_000)
    v = int(f.value.iloc[-1]) if len(f) else None
    week = int(f.value.iloc[-8]) if len(f) >= 8 else None
    b = market_breadth(store, cfg)
    if v is None:
        verdict = "Mood data not loaded yet"
    elif v <= 24 and (b["pct"] or 0) < 0.3:
        verdict = "Panic: historically when bounces start, but catching a falling knife is risky"
    elif v <= 44:
        verdict = "Fearful market: be selective"
    elif v >= 75:
        verdict = "Euphoric: tops often form here, so tighten up"
    else:
        verdict = "Calm / mixed"
    return {"fng": v, "label": fng_label(v) if v is not None else None, "fng_week_ago": week,
            "breadth": b, "verdict": verdict}


# -------------------------------------------------------------- Smart Money
SMART_METRICS = {   # ccxt implicit method -> (metric name, field)
    "fapiDataGetTopLongShortPositionRatio": ("top_long_pct", "longAccount"),
    "fapiDataGetGlobalLongShortAccountRatio": ("crowd_long_pct", "longAccount"),
    "fapiDataGetOpenInterestHist": ("open_interest_usd", "sumOpenInterestValue"),
    "fapiDataGetTakerlongshortRatio": ("taker_buy_sell", "buySellRatio"),
}


def update_smart_money(store: Store, cfg, fex, symbols):
    for sym in symbols:
        pair = sym.replace("/", "")
        for method, (name, field) in SMART_METRICS.items():
            try:
                rows = getattr(fex, method)({"symbol": pair, "period": "1h", "limit": 500})
                store.upsert_metric(sym, name, [(int(r["timestamp"]), float(r[field])) for r in rows if r.get(field) is not None])
            except Exception as e:
                store.event("warn", "smart-money", f"{sym} {name}: {type(e).__name__}"[:200])
                break
        time.sleep(0.2)


def smart_money_table(store: Store, symbols):
    """Latest positioning per coin. 'Top traders vs crowd' gap is the interesting bit:
    when the biggest accounts lean the opposite way to the crowd, the crowd is usually wrong."""
    out = []
    since = now_ms() - 3 * 86_400_000
    for sym in symbols:
        top, crowd = store.metric(sym, "top_long_pct", since), store.metric(sym, "crowd_long_pct", since)
        oi, taker = store.metric(sym, "open_interest_usd", since), store.metric(sym, "taker_buy_sell", since)
        if top.empty:
            continue
        oi_chg = (oi.value.iloc[-1] / oi.value.iloc[-25] - 1) if len(oi) > 25 else None
        out.append({"symbol": sym, "top_long": top.value.iloc[-1], "crowd_long": crowd.value.iloc[-1] if len(crowd) else None,
                    "oi_usd": oi.value.iloc[-1] if len(oi) else None, "oi_24h": oi_chg,
                    "taker": taker.value.tail(6).mean() if len(taker) else None})
    return out


# ------------------------------------------------------------- News & Gov
FEEDS = {
    "CoinDesk": "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "Cointelegraph": "https://cointelegraph.com/rss",
    "Decrypt": "https://decrypt.co/feed",
    "The Block": "https://www.theblock.co/rss.xml",
    "Bitcoin Magazine": "https://bitcoinmagazine.com/.rss/full/",
}
POS = {"approve": 2, "approval": 2, "approved": 2, "reassure": 3, "reassures": 3, "calm": 1, "backstop": 2,
       "support": 1, "adopt": 1, "adoption": 1, "inflow": 1, "inflows": 1, "rally": 2, "surge": 2, "soar": 2,
       "rebound": 2, "recover": 1, "recovery": 1, "bullish": 2, "reserve": 1, "rate cut": 2, "clarity": 2,
       "partnership": 1, "record high": 2, "etf launch": 2, "legal win": 2, "dismiss": 2, "patched": 1}
NEG = {"hack": -3, "hacked": -3, "exploit": -3, "breach": -2, "stolen": -3, "drain": -2, "ban": -3, "bans": -3,
       "crackdown": -3, "lawsuit": -2, "sues": -2, "charged": -2, "fraud": -3, "collapse": -3, "crash": -2,
       "plunge": -2, "liquidation": -2, "liquidations": -2, "outflow": -1, "outflows": -1, "bearish": -2,
       "sell-off": -2, "selloff": -2, "rate hike": -2, "investigation": -2, "delist": -2, "insolvent": -3,
       "bankrupt": -3, "warning": -1, "fear": -1, "panic": -2, "seize": -1, "seized": -1}
GOV = ["sec", "cftc", "us treasury", "treasury secretary", "treasury department", "white house", "federal reserve",
       "fed", "fomc", "powell", "congress", "senate", "senator", "senators", "regulator", "regulators", "regulation",
       "government", "president", "doj", "irs", "ofac", "fincen", "central bank", "lawmakers", "legislation",
       "executive order", "minister", "eu", "mica", "ftc", "fbi", "strategic reserve", "occ", "fdic"]
HACK = ["hack", "hacked", "hacker", "hackers", "exploit", "exploited", "breach", "stolen", "drained",
        "vulnerability", "vulnerabilities", "attack", "attacker", "north korea", "lazarus"]
AI = ["ai", "artificial intelligence", "anthropic", "openai", "mythos", "llm", "ai agent", "ai agents"]


def _has(text: str, phrase: str) -> bool:
    """Whole-word match, so 'ban' doesn't match 'bank' and 'bill' doesn't match 'billion'."""
    p = phrase.strip()
    suffix = "" if p in NO_SUFFIX else r"(?:s|es|d|ed|ing)?"     # reassure -> reassures/reassured
    return re.search(rf"(?<![a-z0-9]){re.escape(p)}{suffix}(?![a-z0-9])", text) is not None


NO_SUFFIX = {"breach", "ai", "sec", "fed", "eu", "occ", "irs", "doj", "ftc", "fbi", "llm", "ban"}


def _dedupe(words: dict) -> dict:
    """Drop 'inflows' when 'inflow' is listed (the suffix rule already covers it) to avoid double counting."""
    return {k: v for k, v in words.items()
            if not any(k == b + suf for b in words if b != k and b not in NO_SUFFIX for suf in ("s", "es", "d", "ed", "ing"))}


POS, NEG = _dedupe(POS), _dedupe(NEG)


def score_headline(title: str, coins_map: dict):
    t = title.lower().replace("\u2019", "'")
    score = sum(v for k, v in POS.items() if _has(t, k)) + sum(v for k, v in NEG.items() if _has(t, k))
    tags = [name for name, words in (("government", GOV), ("hack", HACK), ("ai", AI)) if any(_has(t, w) for w in words)]
    # "Treasury" = the US Treasury, unless it's a company's "bitcoin treasury"
    if "government" not in tags and _has(t, "treasury") and not re.search(
            r"(bitcoin|btc|crypto|ether|eth|sol|corporate|digital asset|largest)\W+treasur", t):
        tags.insert(0, "government")
    coins = sorted({sym for key, sym in coins_map.items() if re.search(rf"\b{re.escape(key)}\b", t)})
    return max(-5, min(5, score)), tags, coins


def rescore_all(store: Store):
    """Re-score stored headlines (after scoring rules improve)."""
    cmap = coins_map(store)
    rows = store.query("SELECT id, title FROM news")
    with store.conn() as c:
        for r in rows.itertuples():
            sc, tags, coins = score_headline(r.title, cmap)
            c.execute("UPDATE news SET score=?, tags=?, coins=? WHERE id=?", (sc, ",".join(tags), ",".join(coins), r.id))


def coins_map(store: Store):
    names = {"BTC": "bitcoin", "ETH": "ethereum", "SOL": "solana", "XRP": "xrp", "DOGE": "dogecoin", "ADA": "cardano",
             "BNB": "bnb", "AVAX": "avalanche", "LINK": "chainlink", "DOT": "polkadot", "TRX": "tron", "LTC": "litecoin"}
    m = {}
    for u in store.universe():
        base = u["symbol"].split("/")[0]
        m[base.lower()] = base
        if base in names:
            m[names[base]] = base
    return m


def update_news(store: Store, cfg):
    import feedparser
    cmap = coins_map(store)
    new = []
    for source, url in cfg.get("intel", {}).get("news_feeds", FEEDS).items():
        try:
            feed = feedparser.parse(requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0 tradebot"}).content)
        except Exception as e:   # slow/unreachable feed: try again next round; only log if it keeps failing
            fails = int(store.control(f"newsfail_{source}", "0")) + 1
            store.set_control(f"newsfail_{source}", str(fails))
            if fails in (6, 36, 144):
                store.event("warn", "news", f"{source} unreachable {fails} times in a row ({type(e).__name__})")
            continue
        store.set_control(f"newsfail_{source}", "0")
        for e in feed.entries[:40]:
            title = (e.get("title") or "").strip()
            if not title:
                continue
            nid = hashlib.sha1((source + title).encode()).hexdigest()[:16]
            ts = int(time.mktime(e.published_parsed) * 1000) if e.get("published_parsed") else now_ms()
            score, tags, coins = score_headline(title, cmap)
            with store.conn() as c:
                if c.execute("SELECT 1 FROM news WHERE id=?", (nid,)).fetchone():
                    continue
                c.execute("INSERT INTO news(id,ts,source,title,link,score,tags,coins) VALUES(?,?,?,?,?,?,?,?)",
                          (nid, ts, source, title, e.get("link", ""), score, ",".join(tags), ",".join(coins)))
            new.append((nid, ts, source, title, score, tags))
    _alert_big_news(store, cfg, new)
    return len(new)


def _alert_big_news(store: Store, cfg, new):
    """Telegram only for headlines that matter: government/regulation or hacks with a strong tone,
    published in the last 3 hours. Max one alert per 20 minutes so your phone isn't spammed."""
    if not cfg.get("intel", {}).get("news_alerts", True):
        return
    for nid, ts, source, title, score, tags in sorted(new, key=lambda x: -abs(x[4])):
        if now_ms() - ts > 3 * 3_600_000 or abs(score) < 2 or not ({"government", "hack"} & set(tags)):
            continue
        last = float(store.control("last_news_alert", "0"))
        if time.time() - last < 20 * 60:
            break
        icon = "🏛️" if "government" in tags else "🚨"
        mood_word = "positive" if score > 0 else "negative"
        alerts.send(f"{icon} News ({mood_word}, {source}):\n{title}\n\nInformation only. Bots don't trade on headlines yet.")
        store.set_control("last_news_alert", str(time.time()))
        with store.conn() as c:
            c.execute("UPDATE news SET alerted=1 WHERE id=?", (nid,))


def news_feed(store: Store, hours=48, limit=60):
    return store.query("SELECT ts, source, title, link, score, tags, coins FROM news WHERE ts>=? ORDER BY ts DESC LIMIT ?",
                       (now_ms() - hours * 3_600_000, limit))

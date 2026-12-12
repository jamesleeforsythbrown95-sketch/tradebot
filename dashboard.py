"""Tradebot dashboard. Run:  streamlit run dashboard.py
Open on your phone at http://<server-ip>:8501 (protect with DASHBOARD_PASSWORD in .env)."""
import glob
import json
import os

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from tb.trades import round_trips
from tb.config import load_config
from tb.storage import Store, now_ms
from tb.strategies import DESCRIPTIONS, NICE_NAMES

st.set_page_config(page_title="Tradebot", page_icon="📈", layout="wide", initial_sidebar_state="collapsed")
cfg = load_config()
store = Store(cfg["db_path"])
EX = cfg["exchange"]
START = float(cfg["paper"]["starting_cash"])
GREEN, RED, GREY = "#16a34a", "#dc2626", "#9ca3af"

st.markdown("""<style>
  .block-container {padding-top: 1.2rem; padding-bottom: 3rem; max-width: 1100px;}
  div[data-testid="stMetricValue"] {font-size: 1.6rem;}
  .card {border: 1px solid rgba(128,128,128,.25); border-radius: 14px; padding: 14px 16px; margin-bottom: 10px;}
  .muted {opacity: .65; font-size: .9rem;}
  .badge {display:inline-block; padding: 2px 10px; border-radius: 999px; font-size: .8rem; font-weight: 600;}
  .b-green {background: rgba(22,163,74,.15); color: #16a34a;}
  .b-amber {background: rgba(217,119,6,.15); color: #d97706;}
  .b-red {background: rgba(220,38,38,.15); color: #dc2626;}
  .b-grey {background: rgba(128,128,128,.15); color: #888;}
  .big {font-size: 1.15rem; font-weight: 600;}
</style>""", unsafe_allow_html=True)

# ---------- password gate ----------
QUOTES = " \t\r\n'\"‘’“”"


def _norm(x: str) -> str:
    """Forgive phone keyboards: stray spaces and straight/curly quote marks around the password."""
    return (x or "").strip(QUOTES)


pw = _norm(os.environ.get("DASHBOARD_PASSWORD"))
if pw and not st.session_state.get("ok"):
    st.title("📈 Tradebot")
    with st.form("login"):
        entered = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Log in", type="primary", width="stretch")
    if submitted:
        if _norm(entered) == pw:
            st.session_state.ok = True
            st.rerun()
        else:
            st.error("Wrong password. Check capitals, and don't include the ' marks.")
    st.stop()


# ---------- helpers ----------
def ago(ms):
    s = (now_ms() - ms) / 1000
    return "just now" if s < 60 else f"{s/60:.0f} min ago" if s < 3600 else f"{s/3600:.1f} h ago" if s < 172800 else f"{s/86400:.0f} days ago"


def money(x):
    return f"-${abs(x):,.2f}" if x < 0 else f"${x:,.2f}"


def price_fmt(x):
    return f"${x:,.2f}" if x >= 1 else f"${x:,.5f}"


def nz_time(ts_ms):
    return pd.to_datetime(ts_ms, unit="ms", utc=True).dt.tz_convert("Pacific/Auckland")


def badge(text, kind):
    return f'<span class="badge b-{kind}">{text}</span>'


def last_price(sym):
    from tb.stocks import exchange_for
    t = store.ticker(exchange_for(cfg, sym), sym)
    return t[1] if t and t[1] else None


@st.cache_data(ttl=30)
def auto_meta():
    try:
        d = json.load(open(os.path.join(cfg["reports_dir"], "paper_auto.json")))
        out = {s["name"]: s for s in d.get("strategies", [])}
        sp = os.path.join(cfg["reports_dir"], "paper_auto_stocks.json")
        if os.path.exists(sp):
            out.update({s["name"]: s for s in json.load(open(sp)).get("strategies", [])})
        return out, d.get("created")
    except (FileNotFoundError, json.JSONDecodeError):
        return {}, None


def strat_meta(name):
    meta, _ = auto_meta()
    pinned = {s["name"]: {**s, "status": "pinned"} for s in cfg["paper"].get("strategies") or []}
    from tb.scoreboard import _meta as _all_meta
    m = meta.get(name) or pinned.get(name) or _all_meta(cfg).get(name)
    key = (m or {}).get("strategy") or name.rsplit("_", 1)[0]
    return key, (m or {}).get("status", "—"), (m or {}).get("params", {})


STATUS_BADGE = {"promoted": ("Passed all tests", "green"), "watch": ("On watch (missed once)", "amber"),
                "probation": ("On probation", "amber"),
                "experimental": ("Experimental", "grey"),
                "pinned": ("Pinned", "grey"), "—": ("Manual", "grey")}


def portfolio_frame():
    pf = store.query("SELECT * FROM portfolio")
    if pf.empty:
        return pf
    pf["price"] = [last_price(s) or e or 0 for s, e in zip(pf.symbol, pf.entry_price)]
    pf["equity"] = pf.cash + pf.qty * pf.price
    pf["pnl"] = pf.equity - START
    return pf


# ---------- header ----------
hb = store.query("SELECT service, ts FROM heartbeats")
stale = [r.service for r in hb.itertuples() if now_ms() - r.ts > (180_000 if r.service != "lab" else 600_000)]
killed = store.control("kill_switch", "0") == "1"

top_l, top_r = st.columns([3, 1.3])
with top_l:
    st.markdown("## 📈 Tradebot")
    health = badge("🛑 Kill switch ON", "red") if killed else \
        badge("⚠️ " + ", ".join(stale) + " not responding", "amber") if stale else badge("● All systems running", "green")
    st.markdown(f"{badge('PAPER MODE · no real money', 'grey')} &nbsp; {health}", unsafe_allow_html=True)
with top_r:
    if killed:
        if st.button("▶️ Resume trading", width="stretch"):
            store.set_control("kill_switch", "0")
            store.event("risk", "dashboard", "Kill switch released")
            st.rerun()
    else:
        if st.button("🛑 Kill switch", type="primary", width="stretch",
                     help="Sells every open position immediately and stops new trades until you press Resume."):
            store.set_control("kill_switch", "1")
            store.event("risk", "dashboard", "Kill switch ACTIVATED")
            st.rerun()

t_home, t_intel, t_coins, t_stocks, t_strats, t_lab, t_log, t_help = st.tabs(
    ["🏠 Home", "🧠 Intel", "🪙 Crypto", "📈 Stocks", "🤖 Strategies", "🧪 Lab", "📜 Activity", "📋 Report & Help"])


# =========================== HOME ===========================
@st.fragment(run_every="15s")
def home():
    pf = portfolio_frame()
    if pf.empty:
        st.info("👋 No strategies are paper trading yet. The Strategy Lab picks them automatically "
                "once it has tested the coins (it runs by itself; see the 🧪 Lab tab).")
        return
    live = pf[pf.halted != 2]
    total_pnl = pf.pnl.sum()
    capital = START * len(pf)
    today = (live.equity - live.day_start_equity).sum()
    open_n = int((pf.qty > 0).sum())

    try:
        from tb.intel import mood as _mood
        m = _mood(store, cfg)
        if m["fng"] is not None:
            kind = "red" if m["fng"] <= 24 else "amber" if m["fng"] <= 44 else "green" if m["fng"] <= 74 else "amber"
            label = f"Market mood: {m['label']} ({m['fng']}/100)"
            st.markdown(f"{badge(label, kind)} <span class='muted'>{m['verdict']}</span>", unsafe_allow_html=True)
    except Exception:
        pass
    c1, c2 = st.columns(2)
    c1.metric("Total profit / loss", money(total_pnl), f"{total_pnl / capital:+.2%} of ${capital:,.0f} paper money")
    c2.metric("Today (since midnight UTC)", money(today), f"{today / max(live.day_start_equity.sum(), 1):+.2%}")
    c3, c4 = st.columns(2)
    c3.metric("Open trades", f"{open_n} / {cfg['risk']['max_open_positions']}", help="Most trades allowed open at once")
    c4.metric("Strategies running", f"{len(live)}", help="Paper-trading strategies chosen by the Lab. Retired ones are on the 🤖 Strategies tab.")

    # combined balance vs just holding BTC
    eq = store.query("SELECT ts, strategy, equity FROM equity ORDER BY ts")
    if not eq.empty:
        wide = eq.pivot_table(index="ts", columns="strategy", values="equity").ffill()
        pnl = (wide - START).fillna(0).sum(axis=1)
        idx = nz_time(pd.Series(wide.index))
        fig = go.Figure(go.Scatter(x=idx, y=pnl.values, mode="lines", name="Your bots",
                                   line=dict(color=GREEN if pnl.iloc[-1] >= 0 else RED, width=3)))
        btc = store.candles(EX, "BTC/USDT", "1h", since_ms=int(wide.index.min()))
        if len(btc) > 1:
            fig.add_trace(go.Scatter(x=btc.index.tz_convert("Pacific/Auckland"),
                                     y=capital * (btc.close / btc.close.iloc[0] - 1), mode="lines",
                                     name="If you'd just held BTC", line=dict(color=GREY, dash="dot")))
        fig.update_layout(height=300, margin=dict(l=0, r=0, t=30, b=0), title="Profit / loss over time ($)",
                          legend=dict(orientation="h", y=-0.15), hovermode="x unified")
        st.plotly_chart(fig, width="stretch")

    st.markdown("#### Open trades")
    open_pf = pf[pf.qty > 0]
    if open_pf.empty:
        st.caption("No open trades right now. The bots are waiting for their setups.")
    for r in open_pf.itertuples():
        key, status, _ = strat_meta(r.strategy)
        chg = r.price / r.entry_price - 1 if r.entry_price else 0
        st.markdown(f"""<div class="card"><span class="big">{r.symbol.split('/')[0]}</span>
          &nbsp;{badge(f"{chg:+.2%}", 'green' if chg >= 0 else 'red')}
          <div class="muted">{NICE_NAMES.get(key, key)} · bought at {price_fmt(r.entry_price)} · now {price_fmt(r.price)}
          · safety stop {price_fmt(r.stop)}</div></div>""", unsafe_allow_html=True)

    st.markdown("#### Latest trades")
    fills = store.query("SELECT ts, strategy, symbol, side, price, reason FROM fills ORDER BY id DESC LIMIT 8")
    if fills.empty:
        st.caption("No trades yet.")
    for f in fills.itertuples():
        key, _, _ = strat_meta(f.strategy)
        icon = "🟢 Bought" if f.side == "buy" else "🔴 Sold"
        st.markdown(f"{icon} **{f.symbol.split('/')[0]}** at {price_fmt(f.price)} "
                    f"<span class='muted'>· {NICE_NAMES.get(key, key)} · {f.reason} · {ago(f.ts)}</span>",
                    unsafe_allow_html=True)


# =========================== INTEL ===========================
@st.fragment(run_every="60s")
def intel():
    from tb.analyst import latest_review
    from tb.auditor import latest_audit
    from tb.intel import mood, news_feed, smart_money_table
    m = mood(store, cfg)
    st.markdown("#### 🌡️ Market mood")
    if m["fng"] is None:
        st.caption("Loading Fear & Greed data… (the intel bot fetches it hourly)")
    else:
        c1, c2 = st.columns(2)
        c1.metric("Fear & Greed index", f"{m['fng']}/100 · {m['label']}",
                  f"{m['fng'] - m['fng_week_ago']:+d} vs a week ago" if m["fng_week_ago"] is not None else None)
        b = m["breadth"]
        c2.metric("Coins in an uptrend", f"{b['up']} of {b['total']}" if b["total"] else "—",
                  help="Followed coins trading above their 200-hour average")
        st.caption(f"👉 {m['verdict']}")
        f = store.metric("MARKET", "fng", now_ms() - 120 * 86_400_000)
        if len(f):
            fig = go.Figure(go.Scatter(x=nz_time(f.ts), y=f.value, mode="lines", line=dict(width=2)))
            fig.add_hrect(y0=0, y1=25, fillcolor=RED, opacity=0.08, line_width=0)
            fig.add_hrect(y0=75, y1=100, fillcolor=GREEN, opacity=0.08, line_width=0)
            fig.update_layout(height=200, margin=dict(l=0, r=0, t=10, b=0), yaxis=dict(range=[0, 100]))
            st.plotly_chart(fig, width="stretch")

    st.markdown("#### 🐋 Smart money (Binance futures)")
    st.caption("**Top traders long** = share of the biggest accounts' positions that bet on a rise. **Everyone long** = all accounts. "
               "When the big players lean the opposite way to the crowd, the crowd is often wrong.")
    sm = smart_money_table(store, [u["symbol"] for u in store.universe()])
    if sm:
        t = pd.DataFrame([{"Coin": r["symbol"].split("/")[0], "Top traders long": r["top_long"], "Everyone long": r["crowd_long"],
                           "Gap": (r["top_long"] - r["crowd_long"]) if r["crowd_long"] is not None else None,
                           "Open interest 24h": r["oi_24h"], "Buyers vs sellers": r["taker"]} for r in sm])
        st.dataframe(t.style.format({"Top traders long": "{:.0%}", "Everyone long": "{:.0%}", "Gap": "{:+.0%}",
                                     "Open interest 24h": "{:+.1%}", "Buyers vs sellers": "{:.2f}"}, na_rep="—"),
                     width="stretch", hide_index=True)
    else:
        st.caption("Collecting… (updates every 15 minutes)")

    st.markdown("#### 📰 News & government watch")
    only = st.pills("Filter", ["🏛️ Government", "🚨 Hacks", "🤖 AI"], selection_mode="multi", key="newsf")
    nf = news_feed(store, hours=72, limit=80)
    tagmap = {"🏛️ Government": "government", "🚨 Hacks": "hack", "🤖 AI": "ai"}
    if only:
        nf = nf[nf.tags.fillna("").apply(lambda t: any(tagmap[o] in t for o in only))]
    if nf.empty:
        st.caption("No headlines yet (checked every 10 minutes).")
    for r in nf.head(30).itertuples():
        tone = badge(f"{r.score:+d}", "green" if r.score > 0 else "red" if r.score < 0 else "grey")
        tags = " ".join({"government": "🏛️", "hack": "🚨", "ai": "🤖"}.get(t, "") for t in (r.tags or "").split(","))
        st.markdown(f"{tone} {tags} [{r.title}]({r.link}) <span class='muted'>· {r.source} · {ago(r.ts)}</span>",
                    unsafe_allow_html=True)

    st.markdown("#### 🧑‍⚖️ Performance auditor")
    aud = latest_audit(cfg)
    if not aud or not aud["rows"]:
        st.caption("Checks every paper strategy daily against what testing predicted. Nothing to audit yet.")
    else:
        st.caption(f"Last check {ago(aud['ts'])}.")
        for r in aud["rows"]:
            icon = "🔴" if r["verdict"].startswith("DEMOTED") else "🟢" if r["verdict"].startswith("READY") else "⚪"
            st.markdown(f"{icon} **{r['strategy']}**: {r['verdict']} <span class='muted'>· {r['days']} days · "
                        f"{r['trades']} trades · live {r['live_return']:+.1%}</span>", unsafe_allow_html=True)

    st.markdown("#### 🧠 Claude research analyst")
    text, when = latest_review(cfg)
    status = store.control("analyst_status", "idle")
    if not os.environ.get("ANTHROPIC_API_KEY"):
        st.caption("Switched off: add ANTHROPIC_API_KEY to the server's .env file to get a weekly written review.")
    else:
        if status == "writing" or store.control("analyst_request", "0") == "1":
            st.info("✍️ Analyst is writing a review (1–2 minutes)…")
        elif st.button("Ask the analyst for a review now"):
            store.set_control("analyst_request", "1")
            st.rerun()
    if text:
        with st.expander(f"Latest review · {ago(when * 1000)}", expanded=True):
            st.markdown(text)


# =========================== COINS ===========================
@st.cache_data(ttl=600)
def lab_best_by_coin():
    files = sorted(glob.glob(f"{cfg['reports_dir']}/lab_2*.json"))
    if not files:
        return {}
    best = {}
    for r in json.load(open(files[-1])).get("results", []):
        b = best.get(r["symbol"])
        if not b or r["out_of_sample"]["sharpe"] > b["out_of_sample"]["sharpe"]:
            best[r["symbol"]] = r
    return best


@st.fragment(run_every="30s")
def coins():
    uni = store.universe() or [{"symbol": s, "rank": i + 1, "quote_volume": None, "slippage_bps": None}
                               for i, s in enumerate(cfg["symbols"])]
    best = lab_best_by_coin()
    rows = []
    for u in uni:
        c = store.candles(EX, u["symbol"], "1h", limit=169)
        px = last_price(u["symbol"]) or (c.close.iloc[-1] if len(c) else None)
        rows.append({"#": u["rank"], "Coin": u["symbol"].split("/")[0], "Price": px,
                     "24h": px / c.close.iloc[-25] - 1 if px and len(c) >= 25 else None,
                     "7d": px / c.close.iloc[0] - 1 if px and len(c) >= 169 else None,
                     "Daily volume": u["quote_volume"],
                     "Best strategy": NICE_NAMES.get(best[u["symbol"]]["strategy"], "") if u["symbol"] in best else "—",
                     "Lab verdict": ("✅ Passed" if best[u["symbol"]]["verdict"]["promote_to_paper"] else "❌ Not yet")
                     if u["symbol"] in best else "Not tested yet"})
    t = pd.DataFrame(rows)
    st.caption(f"Following the top {len(t)} coins by trading volume. The list refreshes itself weekly.")
    st.dataframe(t.style.format({"Price": lambda v: price_fmt(v) if v else "—", "24h": "{:+.1%}", "7d": "{:+.1%}",
                                 "Daily volume": lambda v: f"${v/1e6:,.0f}M" if v else "—"}, na_rep="—")
                 .map(lambda v: f"color: {GREEN}" if isinstance(v, float) and v > 0 else
                      f"color: {RED}" if isinstance(v, float) and v < 0 else "", subset=["24h", "7d"]),
                 width="stretch", hide_index=True, height=min(38 * len(t) + 40, 600))

    sym = st.selectbox("Chart a coin", [u["symbol"] for u in uni], format_func=lambda s: s.split("/")[0])
    detailed = sym in cfg["minute_symbols"]
    df = store.candles(EX, sym, "1m", limit=24 * 60) if detailed else store.candles(EX, sym, "1h", limit=24 * 7)
    if len(df):
        fig = go.Figure(go.Candlestick(x=df.index.tz_convert("Pacific/Auckland"), open=df.open, high=df.high,
                                       low=df.low, close=df.close, name=sym))
        fills = store.query("SELECT ts, side, price FROM fills WHERE symbol=? AND ts>=?", (sym, int(df.ts.iloc[0])))
        for side, color, sym_ in (("buy", GREEN, "triangle-up"), ("sell", RED, "triangle-down")):
            f = fills[fills.side == side]
            if len(f):
                fig.add_trace(go.Scatter(x=nz_time(f.ts), y=f.price, mode="markers", name=side.title(),
                                         marker=dict(color=color, size=12, symbol=sym_)))
        fig.update_layout(height=380, margin=dict(l=0, r=0, t=30, b=0), xaxis_rangeslider_visible=False,
                          title=f"{sym.split('/')[0]}: last {'24 hours (1-min candles)' if detailed else '7 days (hourly candles)'}",
                          legend=dict(orientation="h", y=-0.12))
        st.plotly_chart(fig, width="stretch")


# =========================== STOCKS ===========================
@st.cache_data(ttl=600)
def stock_lab_best():
    files = sorted(glob.glob(f"{cfg['reports_dir']}/lab_stocks_*.json"))
    best = {}
    if files:
        for r in json.load(open(files[-1])).get("results", []):
            b = best.get(r["symbol"])
            if not b or r["out_of_sample"]["sharpe"] > b["out_of_sample"]["sharpe"]:
                best[r["symbol"]] = r
    return best


@st.fragment(run_every="60s")
def stocks_tab():
    from tb import stocks
    if not stocks.enabled():
        st.info("Stocks are switched off: add your Alpaca paper keys to the server's .env file.")
        return
    clk = stocks.market_clock()
    if clk.get("is_open"):
        st.markdown(badge("● US market OPEN", "green"), unsafe_allow_html=True)
    else:
        nxt = clk.get("next_open")
        when = pd.Timestamp(nxt).tz_convert("Pacific/Auckland").strftime("%a %d %b, %-I:%M%p NZT") if nxt else "—"
        st.markdown(f"{badge('US market closed', 'grey')} <span class='muted'>opens {when}</span>", unsafe_allow_html=True)
    st.caption("Paper trading only. Stock trades happen while the US market is open (about 3:30am–10am NZ time on weekdays).")
    best = stock_lab_best()
    rows = []
    for sym in stocks.symbols(cfg):
        c = store.candles(stocks.EXCHANGE, sym, "1d", limit=23)
        if c.empty:
            continue
        px = last_price(sym) or c.close.iloc[-1]
        rows.append({"Ticker": sym, "Price": px,
                     "Today": px / c.close.iloc[-2] - 1 if len(c) >= 2 else None,
                     "1 month": px / c.close.iloc[0] - 1 if len(c) >= 22 else None,
                     "Best strategy": NICE_NAMES.get(best[sym]["strategy"], "") if sym in best else "—",
                     "Lab verdict": ("✅ Passed" if best[sym]["verdict"]["promote_to_paper"] in (True, "True") else "❌ Not yet")
                     if sym in best else "Not tested yet"})
    if not rows:
        st.caption("Downloading stock history… (first time takes a few minutes)")
        return
    t = pd.DataFrame(rows)
    st.dataframe(t.style.format({"Price": "${:,.2f}", "Today": "{:+.2%}", "1 month": "{:+.1%}"}, na_rep="—")
                 .map(lambda v: f"color: {GREEN}" if isinstance(v, float) and v > 0 else
                      f"color: {RED}" if isinstance(v, float) and v < 0 else "", subset=["Today", "1 month"]),
                 width="stretch", hide_index=True, height=min(38 * len(t) + 40, 600))
    sym = st.selectbox("Chart a stock", [r["Ticker"] for r in rows], key="stock_chart")
    df = store.candles(stocks.EXCHANGE, sym, "1d", limit=130)
    fig = go.Figure(go.Candlestick(x=df.index, open=df.open, high=df.high, low=df.low, close=df.close, name=sym))
    fills = store.query("SELECT ts, side, price FROM fills WHERE symbol=?", (sym,))
    for side, color, mk in (("buy", GREEN, "triangle-up"), ("sell", RED, "triangle-down")):
        f = fills[fills.side == side]
        if len(f):
            fig.add_trace(go.Scatter(x=pd.to_datetime(f.ts, unit="ms", utc=True), y=f.price, mode="markers",
                                     name=side.title(), marker=dict(color=color, size=12, symbol=mk)))
    fig.update_layout(height=360, margin=dict(l=0, r=0, t=30, b=0), xaxis_rangeslider_visible=False,
                      title=f"{sym}: last 6 months (daily)", legend=dict(orientation="h", y=-0.12))
    st.plotly_chart(fig, width="stretch")


# =========================== STRATEGIES ===========================
def strategies():
    pf = portfolio_frame()
    if pf.empty:
        st.info("No strategies yet. The Lab assigns them after testing.")
        return
    _, created = auto_meta()
    if created:
        st.caption(f"Strategies chosen by the Strategy Lab run of {created[:8]}. "
                   "**Passed all tests** = cleared every check. **On probation** = narrowly missed one check, "
                   "so it's being watched with paper money only.")
    from tb.scoreboard import scoreboard
    st.markdown("#### 🏅 Scoreboard: live paper profit / loss")
    st.caption("Grades need 3+ completed trades. **A** over +5% with a small worst fall · **B** over +2% · **C** break-even or better "
               "· **D** small loss · **F** over −3%. Lanes: **promoted** passed every test · **probation** narrowly missed one · "
               "**experimental** your ideas, being tried live with paper money. "
               "👻 **Shadow** = buys a safety rule blocked, tracked as if they'd happened (no money; slightly optimistic).")
    sb = scoreboard(store, cfg)
    if not sb.empty:
        st.dataframe(sb.drop(columns=["name", "Lab Sharpe"]).style.format(
            {"P&L $": lambda v: money(v), "P&L %": "{:+.2%}", "Win rate": "{:.0%}", "Avg trade": "{:+.2%}",
             "Best": "{:+.2%}", "Worst": "{:+.2%}", "Worst fall": "{:.1%}", "Shadow avg": "{:+.2%}"}, na_rep="—")
            .map(lambda v: f"color: {GREEN}" if isinstance(v, float) and v > 0 else f"color: {RED}" if isinstance(v, float) and v < 0 else "",
                 subset=["P&L $", "P&L %"]), width="stretch", hide_index=True)
    st.divider()
    fills = store.query("SELECT strategy, side, price, qty, fee FROM fills ORDER BY id")
    show_retired = st.toggle("Show retired strategies", value=False)
    for r in pf.sort_values("pnl", ascending=False).itertuples():
        if r.halted == 2 and not show_retired:
            continue
        key, status, params = strat_meta(r.strategy)
        label, kind = STATUS_BADGE.get(status, ("Manual", "grey"))
        if r.halted == 1:
            label, kind = "Halted: hit loss limit", "red"
        elif r.halted == 2:
            label, kind = "Retired", "grey"
        f = fills[fills.strategy == r.strategy]
        trade_rets = round_trips(f)
        sells, wins = trade_rets, sum(t > 0 for t in trade_rets)
        st.markdown(f"""<div class="card">
          <span class="big">{NICE_NAMES.get(key, key)} · {r.symbol.split('/')[0]}</span> &nbsp;{badge(label, kind)}
          &nbsp;{badge(money(r.pnl) + f" ({r.pnl / START:+.1%})", 'green' if r.pnl >= 0 else 'red')}
          <div class="muted">{DESCRIPTIONS.get(key, '')}</div>
          <div class="muted">{'Holding now' if r.qty > 0 else 'Waiting'} · {len(sells)} completed trades
          {f'· {wins}/{len(sells)} winners' if sells else ''} · balance {money(r.equity)}</div></div>""",
                    unsafe_allow_html=True)
        if r.halted == 1 and st.button(f"Reset {r.strategy} (I've reviewed why it halted)", key=f"reset_{r.strategy}"):
            with store.conn() as c:
                c.execute("UPDATE portfolio SET halted=0, peak_equity=cash+qty*entry_price WHERE strategy=?", (r.strategy,))
            store.event("risk", "dashboard", f"Halt manually reset on {r.strategy}")
            st.rerun()


# =========================== LAB ===========================
GATE_TEXT = {
    "oos_sharpe_above_0.5": "Steady returns for the risk taken (Sharpe above 0.5)",
    "oos_profit_factor_above_1.2": "Wins outweigh losses by 20%+",
    "oos_drawdown_under_25pct": "Worst fall under 25%",
    "majority_windows_profitable": "Profitable in most test periods",
    "enough_trades": "Enough trades to trust (30+)",
    "holdout_positive": "Made money on the locked-away recent data",
    "holdout_not_halted": "Never hit the 15% loss limit on the locked-away data",
}


@st.fragment(run_every="20s")
def lab_status():
    status = store.control("lab_status", "idle")
    c1, c2 = st.columns([3, 1.2])
    with c1:
        if status.startswith("running"):
            st.info(f"🔬 Lab is running: {status.replace('running: ', '')}")
        else:
            files = sorted(glob.glob(f"{cfg['reports_dir']}/lab_*.json"))
            when = ago(os.path.getmtime(files[-1]) * 1000) if files else "never"
            st.caption(f"Last run: **{when}**. Runs automatically every {cfg['lab']['every_days']} days.")
    with c2:
        pending = store.control("lab_request", "0") == "1"
        if st.button("Run Lab now", width="stretch", disabled=status.startswith("running") or pending,
                     help="Retests every strategy on every coin. Takes 20 to 60 minutes; trading continues meanwhile."):
            store.set_control("lab_request", "1")
            st.rerun()
        if pending:
            st.caption("Queued, starting within a minute…")


def lab():
    lab_status()
    files = sorted(glob.glob(f"{cfg['reports_dir']}/lab_*.json"), reverse=True)
    if not files:
        st.info("No Lab results yet. The first run starts automatically once price history has downloaded.")
        return
    f = st.selectbox("Report", files, format_func=lambda p: ("📈 Stocks · " if "stocks" in p else "🪙 Crypto · ")
                     + os.path.basename(p).replace("lab_stocks_", "").replace("lab_", "")[:15].replace("_", " "))
    rep = json.load(open(f))
    summ = rep.get("strategy_summary")
    if summ:
        st.markdown("#### Which strategies work across many coins?")
        st.caption("A strategy that works on lots of coins is far more trustworthy than one that worked once (which may be luck).")
        for s in summ:
            st.markdown(f"""<div class="card"><span class="big">{s['name']}</span> &nbsp;
              {badge(f"passed on {s['coins_passed']} of {s['coins_tested']} coins", 'green' if s['coins_passed'] else 'grey')}
              <div class="muted">Profitable on {s['coins_profitable']} coins · beat just-holding on {s['coins_beat_hold']}
              · typical return {s['median_return']:+.1%}</div></div>""", unsafe_allow_html=True)

    rows = []
    for i, r in enumerate(rep["results"]):
        o, h = r["out_of_sample"], r["holdout"]
        rows.append({"i": i, "Coin": r["symbol"].split("/")[0], "Strategy": NICE_NAMES.get(r["strategy"], r["strategy"]),
                     "Result": "✅ Passed" if r["verdict"]["promote_to_paper"] else f"❌ Failed {r.get('gates_failed', '?')} check(s)",
                     "Return": o["total_return"], "Just holding": o.get("buy_hold_return"), "Worst fall": o["max_drawdown"],
                     "Sharpe": o["sharpe"], "Trades": o["trades"], "Recent data": h["total_return"]})
    t = pd.DataFrame(rows).sort_values("Sharpe", ascending=False)
    only_pass = st.toggle("Only show passes", value=False)
    if only_pass:
        t = t[t.Result.str.startswith("✅")]
    st.markdown("#### Every test")
    st.dataframe(t.drop(columns="i").style.format({"Return": "{:+.1%}", "Just holding": "{:+.1%}", "Worst fall": "{:.1%}",
                                                   "Sharpe": "{:.2f}", "Recent data": "{:+.1%}"}),
                 width="stretch", hide_index=True, height=min(38 * len(t) + 40, 500))
    if len(t):
        pick = st.selectbox("Why did it pass or fail?", t.i.tolist(),
                            format_func=lambda i: f"{rows[i]['Coin']} · {rows[i]['Strategy']}")
        r = rep["results"][pick]
        for k, ok in r["verdict"]["checks"].items():
            st.markdown(f"{'✅' if ok in (True, 'True') else '❌'} {GATE_TEXT.get(k, k)}")
        st.line_chart(pd.Series(r["oos_equity"]), height=220)
        st.caption("Balance of $10,000 through the out-of-sample test periods.")


# =========================== ACTIVITY ===========================
@st.fragment(run_every="20s")
def activity():
    kinds = {"Trades": "trade", "Risk decisions": "risk", "Info": "info", "Warnings": "warn", "Errors": "error"}
    pick = st.pills("Show", list(kinds), default=["Trades", "Risk decisions", "Warnings", "Errors"], selection_mode="multi")
    ev = store.query("SELECT ts, level, source, message FROM events ORDER BY id DESC LIMIT 300")
    ev = ev[ev.level.isin([kinds[p] for p in pick or []])]
    if ev.empty:
        st.caption("Nothing to show.")
        return
    ev["When"] = nz_time(ev.ts).dt.strftime("%d %b %H:%M")
    st.dataframe(ev[["When", "source", "message"]].rename(columns={"source": "From", "message": "What happened"}),
                 width="stretch", hide_index=True, height=500)


# =========================== HELP ===========================
def report_box():
    from tb.report import claude_report, daily_summary
    st.markdown("#### 📋 Copy report for Claude")
    st.caption("A text summary of everything (trades, strategies, Lab results, problems). Contains no passwords or keys. "
               "Tap the copy icon in the box's top-right corner, then paste it into your Claude chat.")
    hours = st.segmented_control("Period", [24, 72, 168], default=24,
                                 format_func=lambda h: {24: "Last day", 72: "3 days", 168: "Week"}[h]) or 24
    text = claude_report(store, cfg, hours)
    st.code(text, language=None, wrap_lines=True, height=320)
    c1, c2 = st.columns(2)
    c1.download_button("Download as file", text, file_name="tradebot_report.txt", width="stretch")
    if c2.button("Send daily summary to Telegram now", width="stretch"):
        from tb import alerts
        st.toast("Sent ✅" if alerts.send(daily_summary(store, cfg)) else "Telegram not set up (check .env)")


def help_tab():
    report_box()
    st.divider()
    st.markdown(f"""
#### How this works
1. **Recorder** follows the top {cfg['universe']['size']} coins and saves every price into its own database.
2. **Strategy Lab** (weekly) tests each strategy on each coin using years of history, with real fees and slippage.
3. Strategies that pass go to **paper trading**: they trade live prices with pretend money so you can see if they really work.
4. **Risk manager** has the final say on every trade, and nothing can override it.

#### Words you'll see
- **Paper trading**: practice trading with fake money on real, live prices.
- **Passed all tests / On probation**: probation means it narrowly missed one test, so it's watched with paper money only.
- **Sharpe**: return compared with how bumpy the ride was. Above 0.5 is decent, above 1 is good.
- **Worst fall (drawdown)**: the biggest drop from a high point. Smaller is better.
- **Out-of-sample**: results on data the strategy was *not* tuned on, the honest version.
- **Recent data (holdout)**: the latest 20% of history, kept hidden until the final check.
- **Just holding**: what you'd have made simply buying the coin and waiting. The bots need to beat this to be worth it.
- **Safety stop**: the price at which a trade is automatically sold to limit the loss.

#### Safety rules (can't be changed by the bots)
- Max loss per trade: **{cfg['risk']['risk_per_trade']:.0%}** of that strategy's balance
- A strategy stops itself after falling **{cfg['risk']['max_drawdown']:.0%}** from its peak
- At most **{cfg['risk']['max_open_positions']}** trades open at once, one strategy per coin
- No new trades if the whole portfolio is down **{cfg['risk']['portfolio_daily_loss_limit']:.0%}** today, or if BTC fell **{cfg['risk']['btc_crash_guard']:.0%}** in 24 hours
- **Kill switch** (top right): sells everything and pauses all trading

*Not financial advice. Most trading strategies lose money after costs. That's why everything is tested first.*
""")


with t_home:
    home()
with t_intel:
    intel()
with t_coins:
    coins()
with t_stocks:
    stocks_tab()
with t_strats:
    strategies()
with t_lab:
    lab()
with t_log:
    activity()
with t_help:
    help_tab()

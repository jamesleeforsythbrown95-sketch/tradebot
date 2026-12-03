"""Real-time dashboard. Run:  streamlit run dashboard.py
Open on your phone at http://<server-ip>:8501 (protect with DASHBOARD_PASSWORD in .env)."""
import glob
import json
import os
import time

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from tb.config import load_config
from tb.storage import Store, now_ms

st.set_page_config(page_title="Tradebot", page_icon="📈", layout="wide")
cfg = load_config()
store = Store(cfg["db_path"])
EX = cfg["exchange"]

# ---------- password gate ----------
QUOTES = " \t\r\n'\"\u2018\u2019\u201c\u201d"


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


def ago(ms):
    s = (now_ms() - ms) / 1000
    return f"{s:.0f}s ago" if s < 120 else f"{s/60:.0f}m ago" if s < 7200 else f"{s/3600:.1f}h ago"


def fmt_money(x):
    return f"${x:,.2f}"


st.title("📈 Tradebot")
st.caption("PAPER TRADING. No real money is at risk.")

# ---------- kill switch (always visible) ----------
killed = store.control("kill_switch", "0") == "1"
c1, c2 = st.columns([3, 1])
with c1:
    if killed:
        st.error("🛑 KILL SWITCH ACTIVE: all positions closed, no new entries.")
    else:
        st.success("✅ System running")
with c2:
    if st.button("Resume" if killed else "🛑 KILL SWITCH", width="stretch",
                 type="secondary" if killed else "primary"):
        store.set_control("kill_switch", "0" if killed else "1")
        store.event("risk", "dashboard", "Kill switch " + ("released" if killed else "ACTIVATED"))
        st.rerun()

tab_live, tab_paper, tab_lab, tab_log = st.tabs(["Live market", "Paper trading", "Strategy Lab", "Risk & log"])


@st.fragment(run_every="10s")
def live():
    hb = store.query("SELECT service, ts FROM heartbeats")
    cols = st.columns(max(1, len(hb)))
    for col, (_, r) in zip(cols, hb.iterrows()):
        fresh = now_ms() - r.ts < 120_000
        col.metric(r.service, "🟢 live" if fresh else "🔴 stale", ago(r.ts))
    sym = st.selectbox("Symbol", cfg["symbols"], key="live_sym")
    tk = store.ticker(EX, sym)
    df = store.candles(EX, sym, "1m", limit=24 * 60)
    if tk:
        chg = (tk[1] / df["close"].iloc[0] - 1) if len(df) else 0
        st.metric(f"{sym} last price", fmt_money(tk[1]), f"{chg:+.2%} (24h)")
        st.caption(f"updated {ago(tk[0])}")
    if len(df):
        fig = go.Figure(go.Candlestick(x=df.index, open=df.open, high=df.high, low=df.low, close=df.close))
        fig.update_layout(height=380, margin=dict(l=0, r=0, t=10, b=0), xaxis_rangeslider_visible=False)
        st.plotly_chart(fig, width="stretch")


@st.fragment(run_every="15s")
def paper():
    pf = store.query("SELECT * FROM portfolio")
    if pf.empty:
        st.info("Paper trader not started yet.")
        return
    start = cfg["paper"]["starting_cash"]
    rows = []
    for _, p in pf.iterrows():
        tk = store.ticker(EX, p.symbol)
        px = tk[1] if tk else p.entry_price
        eq = p.cash + p.qty * (px or 0)
        rows.append({"Strategy": p.strategy, "Symbol": p.symbol, "Equity": eq,
                     "P&L": eq / start - 1, "Position": "LONG" if p.qty > 0 else "flat",
                     "Entry": p.entry_price or None, "Stop": p.stop or None,
                     "Status": "HALTED" if p.halted else "active"})
    tbl = pd.DataFrame(rows)
    total = tbl["Equity"].sum()
    st.metric("Total paper equity", fmt_money(total), f"{total / (start * len(tbl)) - 1:+.2%}")
    st.dataframe(tbl.style.format({"Equity": fmt_money, "P&L": "{:+.2%}", "Entry": "{:,.2f}", "Stop": "{:,.2f}"},
                                  na_rep="-"), width="stretch", hide_index=True)

    eq = store.query("SELECT ts, strategy, equity FROM equity ORDER BY ts")
    if not eq.empty:
        eq["time"] = pd.to_datetime(eq.ts, unit="ms", utc=True)
        fig = go.Figure()
        for name, g in eq.groupby("strategy"):
            fig.add_trace(go.Scatter(x=g.time, y=g.equity, name=name, mode="lines"))
        # buy-and-hold benchmark for the first symbol
        bsym = cfg["symbols"][0]
        bh = store.candles(EX, bsym, "1h", since_ms=int(eq.ts.min()))
        if len(bh):
            fig.add_trace(go.Scatter(x=bh.index, y=start * bh.close / bh.close.iloc[0],
                                     name=f"Buy & hold {bsym}", line=dict(dash="dot", color="grey")))
        fig.update_layout(height=360, margin=dict(l=0, r=0, t=10, b=0), legend=dict(orientation="h"))
        st.plotly_chart(fig, width="stretch")

    st.subheader("Recent trades")
    fills = store.query("SELECT ts, strategy, symbol, side, qty, price, fee, reason FROM fills ORDER BY id DESC LIMIT 50")
    if not fills.empty:
        fills["ts"] = pd.to_datetime(fills.ts, unit="ms", utc=True).dt.tz_convert("Pacific/Auckland").dt.strftime("%d %b %H:%M")
    st.dataframe(fills, width="stretch", hide_index=True)

    halted = pf[pf.halted == 1].strategy.tolist()
    if halted:
        who = st.selectbox("Halted strategy", halted)
        if st.button(f"Reset halt on {who} (I've reviewed why it halted)"):
            with store.conn() as c:
                c.execute("UPDATE portfolio SET halted=0, peak_equity=cash+qty*entry_price WHERE strategy=?", (who,))
            store.event("risk", "dashboard", f"Halt manually reset on {who}")
            st.rerun()


def lab():
    files = sorted(glob.glob(f"{cfg['reports_dir']}/lab_*.json"), reverse=True)
    if not files:
        st.info("No Strategy Lab reports yet. Run:  python -m tb.cli lab")
        return
    f = st.selectbox("Report", files, format_func=lambda p: os.path.basename(p))
    rep = json.load(open(f))
    rows = []
    for r in rep["results"]:
        o, h = r["out_of_sample"], r["holdout"]
        rows.append({"Symbol": r["symbol"], "Strategy": r["strategy"],
                     "Verdict": "✅ PROMOTE" if r["verdict"]["promote_to_paper"] else "❌ reject",
                     "OOS return": o["total_return"], "Buy & hold": o["buy_hold_return"],
                     "Sharpe": o["sharpe"], "Max DD": o["max_drawdown"], "Trades": o["trades"],
                     "Windows +": o["pct_windows_profitable"], "Holdout": h["total_return"],
                     "Params": json.dumps(r["recommended_params"])})
    t = pd.DataFrame(rows).sort_values("Sharpe", ascending=False)
    st.dataframe(t.style.format({"OOS return": "{:+.1%}", "Buy & hold": "{:+.1%}", "Max DD": "{:.1%}",
                                 "Holdout": "{:+.1%}", "Windows +": "{:.0%}", "Sharpe": "{:.2f}"}),
                 width="stretch", hide_index=True)
    st.caption("OOS = out-of-sample walk-forward (parameters picked on the past, scored on the future). "
               "Holdout = final 20% of history, never seen during selection.")
    pick = st.selectbox("Details", range(len(rep["results"])),
                        format_func=lambda i: f"{rep['results'][i]['symbol']} {rep['results'][i]['strategy']}")
    r = rep["results"][pick]
    eq = pd.Series(r["oos_equity"])
    st.line_chart(eq, height=250)
    st.write("Selector checks:", r["verdict"]["checks"])
    st.dataframe(pd.DataFrame(r["windows"]), width="stretch", hide_index=True)


@st.fragment(run_every="15s")
def log():
    ev = store.query("SELECT ts, level, source, message FROM events ORDER BY id DESC LIMIT 200")
    if not ev.empty:
        ev["ts"] = pd.to_datetime(ev.ts, unit="ms", utc=True).dt.tz_convert("Pacific/Auckland").dt.strftime("%d %b %H:%M:%S")
    lv = st.multiselect("Levels", ["trade", "risk", "info", "warn", "error"], default=["trade", "risk", "warn", "error"])
    st.dataframe(ev[ev.level.isin(lv)], width="stretch", hide_index=True)
    st.write("Hard risk rules (not changeable by the learning loop):", cfg["risk"])


with tab_live:
    live()
with tab_paper:
    paper()
with tab_lab:
    lab()
with tab_log:
    log()

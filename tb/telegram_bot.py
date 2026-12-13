"""💬 Telegram commands: text your bot and it answers.

Only messages from YOUR chat (TELEGRAM_CHAT_ID) are answered; anyone else is ignored.
Commands (with or without a slash): status · report · trades · road · stop · resume · help"""
import os
import time

import requests

from . import alerts
from .storage import Store, now_ms

HELP = ("🤖 Commands:\n"
        "status: bots, profit, open trades\n"
        "report: today's summary\n"
        "trades: last 10 trades\n"
        "road: road to real money\n"
        "stop: pause all new trades (kill switch)\n"
        "resume: start trading again\n"
        "help: this list")


def _status(store: Store, cfg) -> str:
    from .lanes import PASSED, lane_series
    now = now_ms()
    hb = store.query("SELECT service, ts FROM heartbeats")
    late = [f"{r.service} ({(now - r.ts) / 60000:.0f} min)" for r in hb.itertuples()
            if now - r.ts > (45 if r.service == "lab" else 10) * 60_000]
    kill = store.control("kill_switch", "0") == "1"
    start = float(cfg["paper"]["starting_cash"])
    pf = store.query("SELECT strategy, symbol, cash, qty, entry_price, halted FROM portfolio")
    act = pf[pf.halted != 2]
    lines = [("🛑 KILL SWITCH ON: no new trades" if kill else "🟢 Running")
             + (" · ⚠️ not responding: " + ", ".join(late) if late else " · all bots OK")]
    P = lane_series(store, (PASSED,), points=10)
    lines.append(f"💰 Passed strategies: ${P['live'] + P['locked']:+,.2f} ({P['active']} passed)")
    total, opens = 0.0, []
    for r in act.itertuples():
        px = r.entry_price
        if r.qty > 0:
            from .stocks import exchange_for
            t = store.ticker(exchange_for(cfg, r.symbol), r.symbol)
            px = t[1] if t else r.entry_price
            opens.append(f"  • {r.strategy}: {px / r.entry_price - 1:+.1%}")
        total += r.cash + r.qty * (px or 0) - start
    lines.append(f"📊 All active strategies: ${total:+,.2f}")
    lines.append(f"📂 Open trades: {len(opens)}" + ("\n" + "\n".join(opens[:12]) if opens else ""))
    return "\n".join(lines)


def _trades(store: Store) -> str:
    f = store.query("SELECT ts, strategy, symbol, side, price, reason FROM fills ORDER BY id DESC LIMIT 10")
    if f.empty:
        return "No trades yet."
    from datetime import datetime, timezone
    return "🧾 Last 10 trades:\n" + "\n".join(
        f"{datetime.fromtimestamp(r.ts / 1000, timezone.utc).strftime('%d %b %H:%M')} UTC · "
        f"{'🟢 BUY' if r.side == 'buy' else '🔴 SELL'} {r.symbol.split('/')[0]} @ {r.price:.6g} · {r.strategy}"
        + (f" · {r.reason[:60]}" if r.reason else "") for r in f.itertuples())


def handle(store: Store, cfg, text: str) -> str:
    cmd = (text or "").strip().lower().lstrip("/").split("@")[0]
    if cmd in ("start", "help", "?", ""):
        return HELP
    if cmd == "status":
        return _status(store, cfg)
    if cmd == "report":
        from .report import daily_summary
        return daily_summary(store, cfg)
    if cmd == "trades":
        return _trades(store)
    if cmd == "road":
        from .road import road_text
        return "🏁 Road to real money\n" + "\n".join(road_text(store, cfg))
    if cmd == "stop":
        store.set_control("tg_stop_asked", str(now_ms()))
        return "⚠️ This pauses ALL new trades (open trades keep their stops). Reply 'stop yes' within 2 minutes to confirm."
    if cmd in ("stop yes", "yes stop"):
        asked = int(store.control("tg_stop_asked", "0") or 0)
        if now_ms() - asked > 120_000:
            return "Send 'stop' first, then 'stop yes' within 2 minutes."
        store.set_control("kill_switch", "1")
        store.event("risk", "telegram", "Kill switch turned ON from Telegram")
        return "🛑 Kill switch ON. No new trades. Send 'resume' to start again."
    if cmd == "resume":
        store.set_control("kill_switch", "0")
        store.event("risk", "telegram", "Kill switch turned OFF from Telegram")
        return "🟢 Trading resumed."
    return "I didn't get that. " + HELP


def poll_forever(store: Store, cfg):
    token, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not (token and chat):
        print("[telegram] TELEGRAM_TOKEN / TELEGRAM_CHAT_ID not set: commands off", flush=True)
        while True:
            store.heartbeat("telegram", {"enabled": False})
            time.sleep(300)
    url = f"https://api.telegram.org/bot{token}"
    offset = int(store.control("tg_offset", "0") or 0)
    while True:
        store.heartbeat("telegram", {"enabled": True})
        try:
            r = requests.get(f"{url}/getUpdates", params={"timeout": 50, "offset": offset}, timeout=60).json()
        except (requests.RequestException, ValueError):
            time.sleep(10)
            continue
        for u in r.get("result", []):
            offset = u["update_id"] + 1
            store.set_control("tg_offset", str(offset))
            m = u.get("message") or {}
            if str((m.get("chat") or {}).get("id")) != str(chat):
                continue                                   # not your chat: ignore silently
            try:
                reply = handle(store, cfg, m.get("text", ""))
            except Exception as e:                         # noqa: BLE001
                reply = f"Sorry, that failed ({type(e).__name__})."
            alerts.send(reply[:4000])

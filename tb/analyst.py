"""Claude Research Analyst: once a week (after the Lab) or on request, Claude reads the
team's full report, the market mood, smart-money positioning, headlines and the auditor's
findings, then writes a review: what's working, what's failing and why, and concrete
experiments to try next. It ADVISES only. It can't change code, settings or risk rules.
Bring its ideas to Claude in chat to have them built and tested.

Needs ANTHROPIC_API_KEY in .env (pay-as-you-go; a weekly review costs cents)."""
import glob
import json
import os
from datetime import datetime, timezone

from . import alerts
from .auditor import latest_audit
from .intel import mood, news_feed, smart_money_table
from .report import claude_report
from .storage import Store
from .strategies import DESCRIPTIONS, PARAM_GRID

SYSTEM = """You are the research analyst on a small crypto trading team for an everyday investor.
The team is PAPER TRADING (no real money yet). You receive the system's data and write a weekly review.
Rules: be honest and specific; cite numbers from the data; never promise profits; most strategies fail after
costs, and saying "nothing works yet" is a valid finding. Prefer simple, testable ideas over clever ones. Watch for
overfitting (an idea that worked on one coin is probably luck). Risk rules are fixed. Don't propose loosening them.
Write in plain English for a non-expert reading on a phone."""

ASK = """Write this week's review in Markdown with exactly these sections:
## Summary (3-4 sentences, phone-friendly)
## What's working
## What's failing and why
## Market context (mood, smart money, news; what it means for the strategies)
## 3 experiments to run next
For each: name, the exact rule in plain English (entry, exit, which coins), why it might work, and how the Lab
should judge it. Either new parameter ranges for existing strategies or a new strategy.
## Risks to watch
Keep it under 900 words."""


def build_context(store: Store, cfg) -> str:
    coins = [u["symbol"] for u in store.universe()][:15]
    m = mood(store, cfg)
    sm = smart_money_table(store, coins)
    news = news_feed(store, hours=168, limit=40)
    aud = latest_audit(cfg)
    parts = [claude_report(store, cfg, 168),
             "\n== MARKET MOOD ==\n" + json.dumps(m, default=str),
             "\n== SMART MONEY (Binance futures; top_long = % of top traders' positions long; crowd_long = % of all accounts long) ==\n"
             + "\n".join(f"{r['symbol']}: top {r['top_long']:.0%} long, crowd {r['crowd_long'] or 0:.0%} long, "
                         f"OI 24h {r['oi_24h'] or 0:+.1%}, taker buy/sell {r['taker'] or 0:.2f}" for r in sm),
             "\n== HEADLINES (last 7 days, score -5..+5, tags) ==\n"
             + "\n".join(f"{r.score:+d} [{r.tags}] {r.source}: {r.title}" for r in news.itertuples()),
             "\n== AUDITOR ==\n" + json.dumps(aud.get("rows", []) if aud else [], default=str),
             "\n== STRATEGY LIBRARY ==\n" + "\n".join(f"{k}: {v} Param grid: {PARAM_GRID.get(k)}" for k, v in DESCRIPTIONS.items())]
    return "\n".join(parts)


def run_analyst(store: Store, cfg) -> str | None:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        store.event("info", "analyst", "Skipped: add ANTHROPIC_API_KEY to .env to switch the analyst on")
        return None
    import anthropic
    client = anthropic.Anthropic(api_key=key)
    msg = client.messages.create(
        model=cfg.get("analyst", {}).get("model", "claude-sonnet-5-5"), max_tokens=2500, system=SYSTEM,
        messages=[{"role": "user", "content": build_context(store, cfg) + "\n\n" + ASK}])
    text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    path = os.path.join(cfg["reports_dir"], f"analyst_{stamp}.md")
    with open(path, "w") as f:
        f.write(text)
    summary = text.split("## What's working")[0].replace("## Summary", "").strip()
    alerts.send("🧠 Weekly analyst review\n\n" + summary[:3000] + "\n\nFull review: dashboard → 🧠 Intel tab.")
    store.event("info", "analyst", f"Review written: {os.path.basename(path)}")
    return path


def latest_review(cfg):
    files = sorted(glob.glob(os.path.join(cfg["reports_dir"], "analyst_*.md")))
    return (open(files[-1]).read(), os.path.getmtime(files[-1])) if files else (None, None)

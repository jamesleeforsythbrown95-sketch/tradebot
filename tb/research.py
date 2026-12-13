"""🔬 Research bot: once a week, Claude studies the Lab and live results and proposes up to 2 new strategy
RECIPES (data built from approved blocks, never code). They're validated, saved to reports/recipes.json,
and the Lab tests them on its next run. Recipes that fail two Lab runs in a row are dropped.

Needs ANTHROPIC_API_KEY in .env (a weekly run costs cents). Without it, the bot just skips."""
import glob
import json
import os
import re
from datetime import datetime, timezone

from . import alerts
from .recipes import BLOCKS, MARKETS, RecipeError, load_book, save_book, strategy_key, validate
from .storage import Store

MAX_NEW, MAX_ACTIVE, MAX_STRIKES = 2, 12, 2
LAB_FILES = {"crypto": "lab_2*.json", "stocks": "lab_stocks_*.json", "stocks_1h": "lab_stockshourly_*.json"}

SYSTEM = """You are the research member of a team of trading bots that look for CONSISTENT strategies (paper trading).
You propose new strategy recipes for the Strategy Lab to test with walk-forward backtests and a holdout.
Be scientific: one clear hypothesis per recipe, simple rules (2-3 entry conditions), avoid copying strategies that
already exist, prefer ideas that could work in the CURRENT market condition, and learn from what failed.
Reply with JSON only."""


def _latest(cfg, market):
    files = sorted(glob.glob(os.path.join(cfg["reports_dir"], LAB_FILES[market])))
    try:
        return json.load(open(files[-1])) if files else None
    except (json.JSONDecodeError, OSError):
        return None


def update_book_from_lab(cfg) -> list[str]:
    """Record each active recipe's latest Lab results; drop ones that keep failing. Returns notes."""
    book, notes = load_book(cfg), []
    for r in book:
        if r.get("status", "active") != "active":
            continue
        lab = _latest(cfg, r["market"])
        if not lab or lab.get("created", "") <= r.get("last_lab", ""):
            continue                                          # not tested since last check
        res = [x for x in lab.get("results", []) if x["strategy"] == strategy_key(r)]
        if not res:
            continue
        r["last_lab"] = lab["created"]
        r["tests"] = r.get("tests", 0) + 1
        passes = [x for x in res if x["verdict"]["promote_to_paper"]]
        near = [x for x in res if x.get("gates_failed", 9) <= 1]
        best = max(res, key=lambda x: x["out_of_sample"]["sharpe"])
        r["last_result"] = {"tested_on": len(res), "passed_on": [x["symbol"] for x in passes],
                            "near_miss_on": [x["symbol"] for x in near if x not in passes],
                            "best": {"symbol": best["symbol"], "sharpe": best["out_of_sample"]["sharpe"],
                                     "return": best["out_of_sample"]["total_return"]}}
        if passes or near:
            r["strikes"] = 0
        else:
            r["strikes"] = r.get("strikes", 0) + 1
            if r["strikes"] >= MAX_STRIKES:
                r["status"] = "dropped"
                notes.append(f"dropped '{r['name']}' (failed {MAX_STRIKES} Lab runs)")
    save_book(cfg, book)
    return notes


def build_context(store: Store, cfg) -> str:
    from .regime import current
    from .report import bear_performers
    L = [f"Today: {datetime.now(timezone.utc):%Y-%m-%d}. Market condition now: crypto {current(store, cfg, 'crypto') or '?'}, "
         f"stocks {current(store, cfg, 'stocks') or '?'} (bull/bear/sideways vs a 200-day average)."]
    for m in MARKETS:
        lab = _latest(cfg, m)
        if not lab:
            continue
        L.append(f"\n## Latest {m} Lab ({lab.get('created')}), per strategy:")
        for v in (lab.get("strategy_summary") or []):
            L.append(f"- {v.get('strategy')}: passed {v.get('coins_passed')}/{v.get('coins_tested')}, "
                     f"median Sharpe {v.get('median_sharpe')}, median return {v.get('median_return')}")
        top = sorted(lab.get("results", []), key=lambda x: -x["out_of_sample"]["sharpe"])[:6]
        L += [f"  top: {x['symbol']} {x['strategy']} Sharpe {x['out_of_sample']['sharpe']:.2f} trades "
              f"{x['out_of_sample']['trades']} {'PASS' if x['verdict']['promote_to_paper'] else 'fail'}" for x in top]
    bp = bear_performers(cfg)
    if bp:
        L.append("\n## Held up in past bear markets: " + "; ".join(
            f"{b['asset']} {b['strategy']} avg {b['avg']:+.2%} over {b['trades']} trades" for b in bp))
    book = load_book(cfg)
    if book:
        L.append("\n## Recipes already tried (don't repeat; learn from results):")
        for r in book[-20:]:
            L.append(f"- [{r.get('status', 'active')}] {r['market']} '{r['name']}': {r.get('idea', '')} -> "
                     f"{json.dumps(r.get('last_result', 'not tested yet'))}")
    L.append("\n## Built-in strategies (already tested every week, don't duplicate): breakout, trend follow (MA cross), "
             "dip buyer (z-score), RSI dip, crowd squeeze (funding), momentum rotation, fear bounce, fear fading, "
             "crash rebound, safe haven.")
    return "\n".join(L)


def _ask_text():
    blocks = "\n".join(f"- {k}{' (needs len)' if v[0] else ''}: {v[1]}; value {v[2][0]}..{v[2][1]}; markets: {v[3]}"
                       for k, v in BLOCKS.items())
    return f"""Propose up to {MAX_NEW} NEW recipes. Use ONLY these blocks:
{blocks}

Markets: crypto (1-hour bars, 30 coins), stocks (daily bars, ~150 US stocks/ETFs), stocks_1h (hourly bars, ~44 liquid names, ~7 bars a day).
A condition is {{"block": name, "len": integer 2-400 (only if needed), "op": "<" or ">", "value": number}}.
Entry: 1-4 conditions, ALL must be true to buy. Exit: 0-4 conditions, ANY true sells. Optional max_hold_bars (integer).
Profit-taking (break-even at +3%, half at +8%, trailing stop) and a 2.5xATR stop are added automatically: don't add stops.
Return exactly: {{"recipes": [{{"id": "short_snake_case", "name": "2-4 words", "idea": "one-sentence hypothesis",
"market": "crypto|stocks|stocks_1h", "entry": [...], "exit": [...], "max_hold_bars": null}}]}}"""


def _parse(text):
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise RecipeError("no JSON in reply")
    return json.loads(m.group(0)).get("recipes", [])


def add_recipes(cfg, proposed) -> tuple[list, list]:
    """Validate and add proposals to the book. Returns (added, rejected reasons)."""
    book = load_book(cfg)
    have_ids = {r["id"] for r in book}
    n_active = sum(r.get("status", "active") == "active" for r in book)
    added, rejected = [], []
    for raw in proposed[:MAX_NEW]:
        try:
            r = validate(raw)
        except (RecipeError, AttributeError, TypeError) as e:
            rejected.append(f"{raw.get('id', '?') if isinstance(raw, dict) else '?'}: {e}")
            continue
        if r["id"] in have_ids:
            r["id"] = (r["id"] + "_" + datetime.now(timezone.utc).strftime("%m%d"))[:24]
        if n_active >= MAX_ACTIVE:
            rejected.append(f"{r['id']}: recipe book full ({MAX_ACTIVE} active)")
            continue
        r.update(status="active", created=datetime.now(timezone.utc).strftime("%Y-%m-%d"), strikes=0, tests=0)
        book.append(r)
        have_ids.add(r["id"])
        n_active += 1
        added.append(r)
    save_book(cfg, book)
    return added, rejected


def run_research(store: Store, cfg) -> dict:
    notes = update_book_from_lab(cfg)
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        store.event("info", "research", "Skipped: add ANTHROPIC_API_KEY to .env to switch the research bot on")
        return {"skipped": "no ANTHROPIC_API_KEY", "notes": notes}
    import anthropic
    client = anthropic.Anthropic(api_key=key)
    msg = client.messages.create(
        model=cfg.get("analyst", {}).get("model", "claude-sonnet-5-5"), max_tokens=2000, system=SYSTEM,
        messages=[{"role": "user", "content": build_context(store, cfg) + "\n\n" + _ask_text()}])
    text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
    try:
        added, rejected = add_recipes(cfg, _parse(text))
    except (RecipeError, json.JSONDecodeError) as e:
        added, rejected = [], [f"reply unreadable: {e}"]
    for m in {r["market"] for r in added}:
        store.set_control("lab_request" if m == "crypto" else "stock_lab_request" if m == "stocks"
                          else "hourly_lab_request", "1")
    lines = ["🔬 Research bot (weekly)"]
    lines += [f"New idea: {r['name']} ({r['market']}): {r['idea']}" for r in added] or ["No new ideas this week."]
    lines += [f"Note: {n}" for n in notes]
    if added:
        lines.append("The Lab tests them on its next run; only passes go to paper trading.")
    alerts.send("\n".join(lines))
    store.event("info", "research", f"{len(added)} new recipe(s), {len(rejected)} rejected" +
                (": " + "; ".join(rejected) if rejected else ""))
    return {"added": added, "rejected": rejected, "notes": notes}


def maybe_research(store: Store, cfg):
    """Once a week (Saturday UTC, US markets closed), when the Lab isn't busy."""
    now = datetime.now(timezone.utc)
    week = now.strftime("%G-W%V")
    if now.weekday() != 5 or store.control("research_week") == week:
        return
    if store.control("lab_status", "idle").startswith("running"):
        return
    store.set_control("research_week", week)
    run_research(store, cfg)

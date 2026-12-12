"""Report courier: once a day, saves the full Claude report into a PRIVATE GitHub repo,
so Claude's scheduled daily review can read it without anyone copy-pasting.

Needs two lines in .env (see .env.example):
  REPORTS_REPO=yourname/tradebot-reports     (a PRIVATE repo)
  REPORTS_TOKEN=github_pat_...               (fine-grained token: only that repo, Contents read & write)
The report contains no passwords or keys."""
import base64
import os

import requests

API = "https://api.github.com"


def _put(repo, token, path, text, message):
    url = f"{API}/repos/{repo}/contents/{path}"
    h = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
         "X-GitHub-Api-Version": "2022-11-28"}
    r = requests.get(url, headers=h, timeout=20)
    sha = r.json().get("sha") if r.status_code == 200 else None
    body = {"message": message, "content": base64.b64encode(text.encode()).decode()}
    if sha:
        body["sha"] = sha
    r = requests.put(url, headers=h, json=body, timeout=30)
    r.raise_for_status()


def publish_report(store, cfg, day: str, hours: int = 24) -> str:
    """Returns 'sent', 'not set up', or an error message (never raises)."""
    repo, token = os.environ.get("REPORTS_REPO", "").strip(), os.environ.get("REPORTS_TOKEN", "").strip()
    if not repo or not token:
        return "not set up"
    try:
        from .report import claude_report
        text = claude_report(store, cfg, hours)
        _put(repo, token, f"daily/{day}.txt", text, f"Daily report {day}")
        _put(repo, token, "latest.txt", text, f"Latest report ({day})")
        store.event("info", "publish", f"Daily report saved to {repo} for Claude's review")
        return "sent"
    except Exception as e:                                       # noqa: BLE001
        msg = f"Couldn't save the daily report to GitHub: {type(e).__name__} {str(e)[:120]}"
        store.event("warn", "publish", msg)
        return msg

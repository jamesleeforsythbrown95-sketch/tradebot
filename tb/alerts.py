"""Phone alerts via Telegram (optional). Set TELEGRAM_TOKEN and TELEGRAM_CHAT_ID in .env."""
import os

import requests


def send(text: str):
    token, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not (token and chat):
        return False
    try:
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      json={"chat_id": chat, "text": text}, timeout=10)
        return True
    except requests.RequestException:
        return False

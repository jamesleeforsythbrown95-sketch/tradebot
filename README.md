# Tradebot

**Phase 2 (current):** follows the top 30 coins (auto-picked weekly), tests every strategy on every coin, sends the best to paper trading automatically, with portfolio-wide risk rules and a phone-friendly dashboard.

## Phase 1 notes (foundation)

A modular crypto research and **paper trading** system. No real money is traded in this version.

| Part | What it does | File |
|---|---|---|
| Recorder | Downloads years of history, then records the live feed 24/7 into its own database. Heals gaps after outages. | `tb/market.py` |
| Storage | One SQLite database: candles, prices, signals, trades, equity, events, controls. | `tb/storage.py` |
| Strategy library | Breakout (volume-confirmed), trend (MA cross), mean reversion. Same code for backtest and live. | `tb/strategies.py` |
| Strategy Lab and Selector | Walk-forward testing with fees and slippage, plus a locked holdout. Promotes only strategies that pass every gate. | `tb/backtest.py` |
| Risk Manager | 1% risk per trade, 50% max position, 15% drawdown halt, 3% daily loss limit, ATR stops. Veto power. | `tb/risk.py` |
| Paper trader | Runs strategies on the live feed with fake money and logs every decision. | `tb/paper.py` |
| Alerts | Telegram message on every trade and every risk event. | `tb/alerts.py` |
| Dashboard | Phone-friendly live view, P&L vs buy-and-hold, trade log, lab results, **kill switch**. | `dashboard.py` |

---

## 1. Get a server (about 15 minutes)

1. Sign up at a cloud host (DigitalOcean, Vultr, Linode...). Create the smallest **Ubuntu 24.04** server with 1–2 GB RAM, in **Sydney or Singapore**. Binance blocks US servers.
2. Connect to it: `ssh root@YOUR_SERVER_IP`
3. Install Docker:
   ```
   curl -fsSL https://get.docker.com | sh
   ```
4. Give the server read-only access to this private repo with a **deploy key**:
   ```
   ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519 -C tradebot-server && cat ~/.ssh/id_ed25519.pub
   ```
   Copy the printed line. In GitHub, go to the repo → **Settings → Deploy keys → Add deploy key**, paste it, and leave "write access" unticked.
5. Download the code:
   ```
   ssh-keyscan github.com >> ~/.ssh/known_hosts
   git clone git@github.com:jamesleeforsythbrown95-sketch/tradebot.git /root/tradebot
   ```
   Later updates: `cd /root/tradebot && git pull && docker compose up -d --build`

## 2. Configure

```
cd /root/tradebot
cp .env.example .env
nano .env          # set DASHBOARD_PASSWORD (and Telegram, below)
```
Strategies, symbols, costs and risk limits are in `config.yaml`.

## 3. Phone alerts (Telegram, 2 minutes)

1. In Telegram, message **@BotFather** → send `/newbot` → follow the prompts → copy the **token**.
2. Send any message to your new bot.
3. Open `https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser. Copy the number after `"chat":{"id":`.
4. Put both in `.env` as `TELEGRAM_TOKEN=` and `TELEGRAM_CHAT_ID=`.

You'll get a message for every paper buy and sell (with price, size and stop), plus every risk halt.

## 4. Start everything

```
docker compose up -d --build
```
The first start downloads about 3 years of hourly history plus 30 days of 1-minute data, which takes a few minutes. Check progress:
```
docker compose logs -f recorder
```

## 5. Open the dashboard

Go to `http://YOUR_SERVER_IP:8501` on your phone and enter your password.

**More secure (recommended):** install [Tailscale](https://tailscale.com) (free) on the server and your phone. Then use `http://<tailscale-ip>:8501` and block port 8501 from the public internet (`ufw allow ssh && ufw enable`).

## 6. Run the Strategy Lab

Once history has downloaded:
```
docker compose run --rm paper python -m tb.cli lab
```
Results appear in the dashboard's **Strategy Lab** tab. For each strategy it shows:
- **OOS**: walk-forward results. Parameters are picked on 12 months of data, then scored on the next 3 months, rolling forward.
- **Holdout**: the most recent 20% of history, hidden until the very end.
- **Verdict**: PROMOTE only if *every* gate passes (Sharpe > 0.5, profit factor > 1.2, drawdown < 25%, most windows profitable, 30+ trades, holdout positive).

To paper-trade a promoted strategy, add it (with its recommended params) under `paper.strategies` in `config.yaml`, then `docker compose restart paper`.

## 7. Backups

```
chmod +x backup.sh && ./backup.sh
```
Schedule it daily (instructions are inside the file). Keeps 14 days.

## Kill switch

The red button in the dashboard closes all paper positions immediately and blocks new entries until you press Resume. A strategy that hits its max drawdown halts itself and stays halted until you reset it from the dashboard.

---

## Rules this system follows
- Signals use completed candles only. Orders fill at the next price with fees and slippage.
- The backtest and the live paper trader share the same strategy and risk code.
- The learning loop (Phase 4) may propose and test strategies, but **cannot change `risk:` settings or move anything to real money**. Only you can.
- Graduation to real money needs 8–12+ weeks of paper trading, 100+ trades, and live results consistent with the backtest. Then start tiny.

## Coming next
- **Phase 2:** more strategies (funding rate, regime filter), multi-strategy portfolio, scheduled lab runs
- **Phase 3:** daily and weekly performance reports, live-vs-backtest drift tracking
- **Phase 4:** Claude research agents (weekly review, diagnose failures, propose and code new strategies)

*Not financial advice. Most trading strategies lose money after costs.*

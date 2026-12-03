#!/bin/bash
# Rebuilds Tradebot with the latest code and installs a 10-minute auto-updater,
# so future updates pushed to GitHub reach the server with no typing.
#   Manual run:  cd /root/tradebot && git pull && bash update.sh
cd /root/tradebot || exit 1
docker compose up -d --build
docker image prune -f >/dev/null 2>&1

cat > /etc/cron.d/tradebot-autoupdate <<'EOF'
*/10 * * * * root cd /root/tradebot && git fetch -q && [ "$(git rev-parse HEAD)" != "$(git rev-parse @{u})" ] && git pull -q && docker compose up -d --build >> /var/log/tradebot-update.log 2>&1
EOF
chmod 644 /etc/cron.d/tradebot-autoupdate
echo "UPDATED. Auto-update every 10 minutes is ON."

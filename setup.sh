#!/bin/bash
export HOME=${HOME:-/root}
# One-shot server setup for Tradebot (Ubuntu 24.04). Safe to run more than once.
#   curl -fsSL https://raw.githubusercontent.com/jamesleeforsythbrown95-sketch/tradebot/main/setup.sh | bash
set -e
export DEBIAN_FRONTEND=noninteractive
REPO="https://github.com/jamesleeforsythbrown95-sketch/tradebot.git"
DIR=/root/tradebot

echo "== 1/5 Updating system and installing tools =="
apt-get update -q && apt-get -y -q upgrade
apt-get -y -q install git fail2ban ufw curl

echo "== 2/5 Installing Docker =="
command -v docker >/dev/null || curl -fsSL https://get.docker.com | sh

echo "== 3/5 Swap memory + firewall + login protection =="
if ! swapon --show | grep -q /swapfile; then
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  grep -q /swapfile /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi
ufw allow OpenSSH >/dev/null && ufw allow 8501/tcp >/dev/null && ufw --force enable >/dev/null
systemctl enable --now fail2ban >/dev/null

echo "== 4/5 Downloading Tradebot =="
if [ -d "$DIR/.git" ]; then git -C "$DIR" pull -q; else git clone -q "$REPO" "$DIR"; fi
cd "$DIR"
if [ ! -f .env ]; then
  cp .env.example .env
  PW="${TB_PASSWORD:-}"
  if [ -z "$PW" ] && [ -e /dev/tty ] && (exec < /dev/tty) 2>/dev/null; then
    while [ ${#PW} -lt 8 ]; do
      read -r -p "Choose a dashboard password (8+ characters): " PW < /dev/tty
    done
  fi
  [ -n "$PW" ] || PW=$(openssl rand -hex 8)   # unattended fallback; see .env
  # write safely even if the password contains & | / or quotes
  PW="$PW" python3 -c "import os,re;p='.env';t=open(p).read();v=os.environ['PW'].strip(' \'\"\u2018\u2019\u201c\u201d');open(p,'w').write(re.sub(r'(?m)^DASHBOARD_PASSWORD=.*$',lambda m:'DASHBOARD_PASSWORD='+v,t))"
fi

echo "== 5/5 Building and starting (takes a few minutes) =="
bash update.sh
sleep 5
docker compose ps
IP=$(curl -fsS -4 https://ifconfig.me 2>/dev/null || hostname -I | awk '{print $1}')
echo
echo "=============================================="
echo " TRADEBOT IS RUNNING"
echo " Dashboard:  http://$IP:8501"
echo " History is downloading - charts fill in over ~10 minutes."
echo "=============================================="

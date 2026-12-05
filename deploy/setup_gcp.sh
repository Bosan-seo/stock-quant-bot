#!/usr/bin/env bash
set -euo pipefail

# GCP e2-micro (1GB RAM) Setup Script for AI Quant Bot v2.0 + Sidecar Ops Bot
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CURRENT_USER="$(whoami)"

echo "=== [1/5] Configuring 2GB Swap Space ==="
if ! swapon --show | grep -q "/swapfile"; then
    if [ ! -f /swapfile ]; then
        sudo fallocate -l 2G /swapfile
        sudo chmod 600 /swapfile
        sudo mkswap /swapfile
    fi
    sudo swapon /swapfile
    if ! grep -q "^/swapfile " /etc/fstab; then
        echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
    fi
    echo "Swap 2GB enabled."
else
    echo "Swap already active."
fi

echo "=== [2/5] Installing System Dependencies ==="
sudo apt-get update -y
sudo apt-get install -y python3-venv python3-pip git fonts-nanum

echo "=== [3/5] Setting up Python Virtualenv & Requirements ==="
cd "$APP_DIR"
if [ ! -d "venv" ]; then
    python3 -m venv venv
fi
./venv/bin/pip install --upgrade pip
./venv/bin/pip install -r requirements.txt

echo "=== [4/5] Configuring Passwordless systemctl Permissions for Ops Bot ==="
SUDOERS_FILE="/etc/sudoers.d/stock-ops-bot"
echo "${CURRENT_USER} ALL=(ALL) NOPASSWD: /bin/systemctl restart stock-bot, /bin/systemctl status stock-bot, /bin/systemctl is-active stock-bot, /bin/journalctl" | sudo tee "$SUDOERS_FILE" > /dev/null
sudo chmod 440 "$SUDOERS_FILE"

echo "=== [5/5] Installing & Starting systemd Services ==="
sed "s|User=bosani02|User=${CURRENT_USER}|g; s|/home/bosani02/stock_bot_project|${APP_DIR}|g" \
    "$APP_DIR/deploy/stock-bot.service" | sudo tee /etc/systemd/system/stock-bot.service > /dev/null

sed "s|User=bosani02|User=${CURRENT_USER}|g; s|/home/bosani02/stock_bot_project|${APP_DIR}|g" \
    "$APP_DIR/deploy/ops-bot.service" | sudo tee /etc/systemd/system/ops-bot.service > /dev/null

sudo systemctl daemon-reload
sudo systemctl enable stock-bot.service ops-bot.service
sudo systemctl restart stock-bot.service ops-bot.service

echo "✅ GCP e2-micro Setup Complete!"
sudo systemctl --no-pager status stock-bot.service ops-bot.service || true

#!/usr/bin/env bash
# Runs the existing Cloudflare tunnel on the server, so panel.offinberd.biz.ua reaches the bot here.
# Usage: sudo bash /opt/newsbot/deploy/tunnel.sh  (asks for the tunnel token, it isn't echoed or kept in shell history)
set -euo pipefail

ARCH=$(dpkg --print-architecture)
DEB=$(mktemp --suffix=.deb)

echo "==> Встановлюю cloudflared"
curl -fsSL -o "$DEB" "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-$ARCH.deb"
sudo dpkg -i "$DEB" >/dev/null
rm -f "$DEB"

read -rsp "Встав токен тунелю і натисни Enter: " TOKEN
echo
[ -n "$TOKEN" ] || { echo "Токен порожній."; exit 1; }

echo "==> Запускаю тунель"
sudo cloudflared service install "$TOKEN"
sleep 5
sudo systemctl --no-pager --lines=5 status cloudflared || true

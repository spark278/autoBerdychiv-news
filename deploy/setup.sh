#!/usr/bin/env bash
# Installs or updates the bot on a Debian/Ubuntu server from ~/newsbot.zip.
# Usage (in the server's home folder, after uploading newsbot.zip):
#   python3 -c "import zipfile; zipfile.ZipFile('newsbot.zip').extract('deploy/setup.sh')" && bash deploy/setup.sh
set -euo pipefail

APP_DIR=/opt/newsbot
BUNDLE="$HOME/newsbot.zip"

[ -f "$BUNDLE" ] || { echo "Не знайдено $BUNDLE. Завантаж newsbot.zip у домашню папку."; exit 1; }

python3 -c 'import sys; sys.exit(sys.version_info < (3, 12))' || {
    echo "Боту потрібен Python 3.12 або новіший. Створи сервер на Ubuntu 24.04."
    exit 1
}

echo "==> Встановлюю системні пакети"
sudo apt-get update -qq
sudo apt-get install -y -qq python3-venv >/dev/null

# The free server has 1 GB of RAM; a swap file keeps pip installs and peaks from killing the bot.
if [ ! -f /swapfile ]; then
    echo "==> Створюю swap 1 ГБ"
    sudo fallocate -l 1G /swapfile && sudo chmod 600 /swapfile
    sudo mkswap /swapfile >/dev/null && sudo swapon /swapfile
    echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

id newsbot >/dev/null 2>&1 || sudo useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin newsbot
sudo mkdir -p "$APP_DIR"

echo "==> Розпаковую код"
# On updates keep the server's own .env and data/ (database, Telegram session) instead of the bundled copies.
sudo python3 - "$BUNDLE" "$APP_DIR" <<'EOF'
import os, sys, zipfile
bundle, app_dir = sys.argv[1], sys.argv[2]
keep_server = os.path.exists(os.path.join(app_dir, ".env"))
with zipfile.ZipFile(bundle) as z:
    for name in z.namelist():
        if keep_server and (name == ".env" or name.startswith("data/")):
            continue
        z.extract(name, app_dir)
print("   оновлення: .env і data/ залишено серверні" if keep_server else "   перше встановлення")
EOF
sudo chown -R newsbot:newsbot "$APP_DIR"
sudo chmod 750 "$APP_DIR"
sudo chmod 600 "$APP_DIR/.env"

echo "==> Встановлюю Python-залежності (кілька хвилин)"
sudo test -x "$APP_DIR/.venv/bin/python" || sudo -u newsbot python3 -m venv "$APP_DIR/.venv"
sudo -u newsbot "$APP_DIR/.venv/bin/pip" install -q --upgrade pip
sudo -u newsbot "$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt" -c "$APP_DIR/requirements.lock"

echo "==> Запускаю службу"
sudo cp "$APP_DIR"/deploy/newsbot.service "$APP_DIR"/deploy/newsbot-backup.service \
    "$APP_DIR"/deploy/newsbot-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable newsbot >/dev/null
sudo systemctl enable --now newsbot-backup.timer >/dev/null
sudo systemctl restart newsbot
sleep 5
sudo systemctl --no-pager --lines=15 status newsbot || true

# The archive holds tokens and the Telegram session, and the server has its own copies now.
rm -f "$BUNDLE"

echo
echo "Готово. Бот працює 24/7 і сам перезапускається після збоїв і перезавантажень."
echo "Логи наживо: sudo journalctl -u newsbot -f"

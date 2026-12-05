#!/bin/bash
# Install or update linksys-mqtt on this host. Safe to run again.
#     sudo ./infra/install.sh           # or run as a normal user with sudo rights
#
# What it does:
#   - a 'linksys-mqtt' system user (nologin, no special rights)
#   - a Python venv in /opt/linksys-mqtt/venv, code copied to /opt/linksys-mqtt/app
#   - /etc/linksys-mqtt.yaml (from config.example.yaml the first time; holds secrets, 640)
#   - the systemd service, enabled and (re)started
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
APP=/opt/linksys-mqtt/app
VENV=/opt/linksys-mqtt/venv
CONF=/etc/linksys-mqtt.yaml
SVC_USER=linksys-mqtt
ME="${SUDO_USER:-$(id -un)}"
MY_GROUP="$(id -gn "$ME")"
as_me() { if [ "$(id -u)" = 0 ] && [ "$ME" != root ]; then sudo -u "$ME" "$@"; else "$@"; fi; }

echo "== user"
id "$SVC_USER" >/dev/null 2>&1 || \
  sudo useradd --system --user-group --home-dir /var/lib/linksys-mqtt --shell /usr/sbin/nologin "$SVC_USER"

echo "== folders"
sudo install -d -m 755 -o "$ME" -g "$MY_GROUP" /opt/linksys-mqtt

echo "== python venv"
[ -x "$VENV/bin/python" ] || as_me python3 -m venv "$VENV"
as_me "$VENV/bin/pip" install -q --upgrade pip >/dev/null
as_me "$VENV/bin/pip" install -q -r "$REPO/requirements.txt"

echo "== code -> $APP"
sudo rsync -a --delete --exclude .git --exclude __pycache__ --exclude .pytest_cache \
  --exclude tests --exclude '.venv' "$REPO/" "$APP/"
sudo chown -R root:root "$APP"
sudo chmod -R a+rX "$APP"

echo "== config"
if ! sudo test -f "$CONF"; then
  sudo install -m 640 -o root -g "$SVC_USER" "$REPO/config.example.yaml" "$CONF"
  echo "   created $CONF from the example — edit it (router password, broker) before it will work:"
  echo "     sudo nano $CONF"
fi
sudo chown root:"$SVC_USER" "$CONF"
sudo chmod 640 "$CONF"

echo "== service"
sudo install -m 644 "$REPO/systemd/linksys-mqtt.service" /etc/systemd/system/linksys-mqtt.service
sudo systemctl daemon-reload
sudo systemctl enable -q linksys-mqtt
sudo systemctl restart linksys-mqtt || true
sleep 3
printf '   linksys-mqtt %s\n' "$(systemctl is-active linksys-mqtt)"
systemctl is-active --quiet linksys-mqtt || sudo journalctl -u linksys-mqtt -n 20 --no-pager || true
echo "Done."

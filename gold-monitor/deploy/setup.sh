#!/usr/bin/env bash
# One-time setup of the Gold SMC monitor on an Ubuntu VPS (22.04 or 24.04).
#
#   bash setup.sh            dashboard only reachable through an SSH tunnel (safest)
#   bash setup.sh --public   dashboard also reachable at http://<server-ip>:8060
#
# Safe to run again: it keeps your .env, database and backups.
set -euo pipefail

PUBLIC=false
[[ "${1:-}" == "--public" ]] && PUBLIC=true

REPO_URL="${REPO_URL:-https://github.com/ManfredNelvin/Trader-skill.git}"
BRANCH="${BRANCH:-main}"
REPO_DIR="${REPO_DIR:-$HOME/Trader-skill}"
APP_DIR="$REPO_DIR/gold-monitor"
DATA_DIR="${DATA_DIR:-$HOME/gold-data}"      # outside the git checkout, so no git command can touch it
BACKUP_DIR="${BACKUP_DIR:-$HOME/gold-backups}"
APP_USER="$(whoami)"
BIND=127.0.0.1
$PUBLIC && BIND=0.0.0.0

step() { printf '\n==> %s\n' "$*"; }

step "Installing system packages"
sudo apt-get update -qq
sudo apt-get install -y -qq python3 python3-venv python3-pip git curl >/dev/null

MEM_MB="$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)"
if (( MEM_MB < 2000 )) && ! swapon --show | grep -q .; then
  step "Adding 2 GB swap (only ${MEM_MB} MB RAM; the 1-year backtest needs headroom)"
  sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile
  sudo mkswap -q /swapfile && sudo swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

step "Getting the code ($BRANCH)"
if [[ -d "$REPO_DIR/.git" ]]; then
  git -C "$REPO_DIR" fetch -q origin "$BRANCH"
  git -C "$REPO_DIR" checkout -q "$BRANCH"
  git -C "$REPO_DIR" pull -q --ff-only origin "$BRANCH"
else
  git clone -q --branch "$BRANCH" "$REPO_URL" "$REPO_DIR"
fi

step "Creating the Python environment"
python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install -q --upgrade pip
"$APP_DIR/venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"

step "Configuring .env"
mkdir -p "$DATA_DIR" "$BACKUP_DIR"
ENV_FILE="$APP_DIR/.env"
[[ -f "$ENV_FILE" ]] || cp "$APP_DIR/.env.example" "$ENV_FILE"
set_env() {  # set_env KEY VALUE: replace the line if present, append it otherwise
  if grep -q "^$1=" "$ENV_FILE"; then sed -i "s|^$1=.*|$1=$2|" "$ENV_FILE"; else echo "$1=$2" >> "$ENV_FILE"; fi
}
set_env GOLD_DB_PATH "$DATA_DIR/gold_smc.db"
set_env RUN_COLLECTOR_IN_WEB false
set_env BACKUP_DIR "$BACKUP_DIR"
chmod 600 "$ENV_FILE"

step "Initialising the database and loading spot prices"
(cd "$APP_DIR" && venv/bin/python -m app.main init-db)

step "Installing services"
for unit in gold-collector.service gold-dashboard.service gold-backup.service; do
  sed -e "s|__USER__|$APP_USER|g" -e "s|__APP_DIR__|$APP_DIR|g" -e "s|__BIND__|$BIND|g" \
    "$APP_DIR/deploy/systemd/$unit.in" | sudo tee "/etc/systemd/system/$unit" >/dev/null
done
sudo cp "$APP_DIR/deploy/systemd/gold-backup.timer" /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable -q --now gold-collector.service gold-dashboard.service gold-backup.timer
sudo systemctl restart gold-collector.service gold-dashboard.service

# Let the update script restart the services without a password (used by auto-deploy)
sudo install -d -m 755 /etc/sudoers.d
echo "$APP_USER ALL=(root) NOPASSWD: /usr/bin/systemctl restart gold-collector.service gold-dashboard.service, /usr/bin/systemctl is-active gold-collector.service gold-dashboard.service" \
  | sudo tee /etc/sudoers.d/gold-monitor >/dev/null
sudo chmod 440 /etc/sudoers.d/gold-monitor
sudo visudo -cq

if $PUBLIC; then
  step "Opening port 8060"
  if command -v ufw >/dev/null && sudo ufw status | grep -q "Status: active"; then
    sudo ufw allow 8060/tcp >/dev/null
  fi
  # Oracle Cloud Ubuntu images block everything but SSH with iptables rules
  if ! sudo iptables -C INPUT -p tcp --dport 8060 -m state --state NEW -j ACCEPT 2>/dev/null; then
    sudo iptables -I INPUT -p tcp --dport 8060 -m state --state NEW -j ACCEPT
  fi
  if command -v netfilter-persistent >/dev/null; then sudo netfilter-persistent save >/dev/null; fi
fi

step "Checking the dashboard"
for _ in $(seq 1 30); do
  if curl -fsS "http://127.0.0.1:8060/health" >/dev/null 2>&1; then ok=1; break; fi
  sleep 2
done
if [[ "${ok:-0}" != 1 ]]; then
  echo "Dashboard did not answer. Logs: journalctl -u gold-dashboard -n 50" >&2
  exit 1
fi

IP="$(curl -fsS --max-time 5 https://api.ipify.org 2>/dev/null || echo '<server-ip>')"
cat <<MSG

Done. Both services start automatically on boot and restart if they crash.
  Database: $DATA_DIR/gold_smc.db   (daily backups in $BACKUP_DIR)
  Logs:     journalctl -u gold-collector -f
MSG
if $PUBLIC; then
  echo "  Dashboard: http://$IP:8060   (also open TCP 8060 in your cloud provider's firewall / security list)"
else
  echo "  Dashboard: on your computer run  ssh -L 8060:127.0.0.1:8060 $APP_USER@$IP  then open http://127.0.0.1:8060"
fi

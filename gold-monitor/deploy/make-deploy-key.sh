#!/usr/bin/env bash
# Creates an SSH key that can ONLY run deploy/update.sh on this server, for GitHub Actions auto-deploy.
# Prints the three values to paste into GitHub (repo Settings > Secrets and variables > Actions).
set -euo pipefail
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
KEY="$HOME/.ssh/gold_deploy"
mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh"
[[ -f "$KEY" ]] || ssh-keygen -q -t ed25519 -N "" -C "github-actions-gold-deploy" -f "$KEY"
LINE="command=\"bash $APP_DIR/deploy/update.sh\",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty $(cat "$KEY.pub")"
touch "$HOME/.ssh/authorized_keys" && chmod 600 "$HOME/.ssh/authorized_keys"
grep -qF "$(cat "$KEY.pub")" "$HOME/.ssh/authorized_keys" || echo "$LINE" >> "$HOME/.ssh/authorized_keys"
IP="$(curl -fsS --max-time 5 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}')"
cat <<MSG
Add these repository secrets in GitHub:

VPS_HOST
$IP

VPS_USER
$(whoami)

VPS_KNOWN_HOSTS
$(ssh-keyscan -t ed25519 localhost 2>/dev/null | sed "s/^localhost/$IP/")

VPS_SSH_KEY   (copy everything including the BEGIN/END lines)
$(cat "$KEY")

This key can only run the update script; it cannot open a shell on the server.
MSG

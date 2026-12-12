#!/usr/bin/env bash
# Pull the latest code and restart. Your .env, database and backups live outside git and are never touched.
# Run by hand on the server, or by the GitHub Actions deploy on every push to main.
set -euo pipefail

# Everything runs inside main(): bash reads the whole function before starting, so the
# git pull below can safely replace this file while it runs.
main() {
  APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  REPO_DIR="$(git -C "$APP_DIR" rev-parse --show-toplevel)"
  BRANCH="${BRANCH:-main}"

  echo "==> Backing up the database first"
  bash "$APP_DIR/deploy/backup.sh"

  echo "==> Pulling $BRANCH"
  before="$(git -C "$REPO_DIR" rev-parse --short HEAD)"
  git -C "$REPO_DIR" fetch -q origin "$BRANCH"
  git -C "$REPO_DIR" checkout -q "$BRANCH"
  git -C "$REPO_DIR" pull -q --ff-only origin "$BRANCH"
  after="$(git -C "$REPO_DIR" rev-parse --short HEAD)"
  echo "    $before -> $after"

  echo "==> Installing requirements"
  "$APP_DIR/venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"

  echo "==> Restarting services"
  sudo systemctl restart gold-collector.service gold-dashboard.service

  for _ in $(seq 1 30); do
    if curl -fsS http://127.0.0.1:8060/health >/dev/null 2>&1; then
      echo "==> Healthy on $after"
      sudo systemctl is-active gold-collector.service gold-dashboard.service
      exit 0
    fi
    sleep 2
  done
  echo "Dashboard did not come back. Logs: journalctl -u gold-dashboard -n 50" >&2
  exit 1
}
main "$@"
exit $?

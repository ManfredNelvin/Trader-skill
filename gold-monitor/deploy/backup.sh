#!/usr/bin/env bash
# Consistent copy of the paper-trading database (safe while the app is writing), kept for 14 days.
set -euo pipefail
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
env_value() { grep -E "^$1=" "$APP_DIR/.env" | tail -1 | cut -d= -f2-; }
DB="$(env_value GOLD_DB_PATH)"
BACKUP_DIR="$(env_value BACKUP_DIR)"
BACKUP_DIR="${BACKUP_DIR:-$HOME/gold-backups}"
mkdir -p "$BACKUP_DIR"
OUT="$BACKUP_DIR/gold_smc-$(date -u +%Y%m%d-%H%M).db"
"$APP_DIR/venv/bin/python" - "$DB" "$OUT" <<'PY'
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
dst.close()
src.close()
PY
gzip -f "$OUT"
find "$BACKUP_DIR" -name 'gold_smc-*.db.gz' -mtime +14 -delete
echo "Backup written: $OUT.gz"

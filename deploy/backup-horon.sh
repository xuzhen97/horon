#!/usr/bin/env bash
# SQLite 安全热备脚本（使用 Python sqlite3.Connection.backup，无需安装 sqlite3 CLI）
set -euo pipefail

DB_PATH="${1:-/var/lib/horon/horon.db}"
BACKUP_DIR="${2:-/var/backups/horon}"
KEEP_DAYS="${KEEP_DAYS:-14}"
PY_BIN="${PY_BIN:-/opt/horon/.venv/bin/python}"

if [[ ! -f "$DB_PATH" ]]; then
  echo "[backup-horon] database not found: $DB_PATH" >&2
  exit 1
fi

mkdir -p "$BACKUP_DIR"
STAMP="$(date +%Y%m%d-%H%M%S)"
OUT_FILE="${BACKUP_DIR}/horon-${STAMP}.db"

"$PY_BIN" - "$DB_PATH" "$OUT_FILE" <<'PY'
import sqlite3
import sys

src_path, dst_path = sys.argv[1], sys.argv[2]
src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True, timeout=30)
dst = sqlite3.connect(dst_path)
try:
    with dst:
        src.backup(dst)
finally:
    dst.close()
    src.close()
PY

find "$BACKUP_DIR" -maxdepth 1 -type f -name 'horon-*.db' -mtime +"$KEEP_DAYS" -delete
echo "[backup-horon] saved: $OUT_FILE"

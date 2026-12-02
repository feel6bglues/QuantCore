#!/usr/bin/env bash
# QuantCore daily post-market incremental data sync (15:20 CST Mon-Fri).
# Skips non-trading days via AShareTradeCalendar, pulls incremental OHLCV + indices + GBBQ,
# and incrementally checks/updates PIT quarterly financials via mootdx MD5 verification.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

mkdir -p "$REPO_ROOT/logs"
LOCK_FILE="/tmp/quantcore_daily_data_sync.lock"
PY_BIN="$REPO_ROOT/.venv/bin/python"

if [[ ! -x "$PY_BIN" ]]; then
  echo "[$(date '+%F %T')] ERROR: Python venv missing at $PY_BIN" >&2
  exit 1
fi

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  echo "[$(date '+%F %T')] WARN: Another QuantCore daily sync is already running; skipping." >&2
  exit 0
fi

echo "=== [$(date '+%F %T')] QuantCore Daily Data Sync Start ==="
"$PY_BIN" "$REPO_ROOT/scripts/sync_a_share_5200_tdxdata.py" \
  --lake-dir "$REPO_ROOT/data_lake" \
  --mode daily \
  --skip-non-trading \
  --sync-gbbq \
  --sync-financials \
  --financials-latest 2
echo "=== [$(date '+%F %T')] QuantCore Daily Data Sync Done ==="

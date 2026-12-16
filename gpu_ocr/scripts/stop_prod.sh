#!/usr/bin/env bash
set -euo pipefail
ROOT="${ROOT:-$HOME/CHARGE_SHEET_OCR}"
cd "$ROOT"
export BATCH_DATA_DIR="$ROOT/data/batch"

# Kill by pattern carefully (full cmdline)
pids=$(ps -eo pid,cmd | awk '/python.*ocr_batch/ && !/awk/ {print $1}')
if [[ -n "${pids}" ]]; then
  echo "killing: $pids"
  kill -9 $pids 2>/dev/null || true
else
  echo "no ocr_batch python processes"
fi
sleep 2
ps -eo pid,cmd | awk '/python.*ocr_batch/ && !/awk/ {print}' || echo STOPPED

.venv/bin/python - <<'PY'
from ocr_batch.config import load_settings
from ocr_batch.jobs import JobStore
s = load_settings()
print("stale_requeued", JobStore(s.jobs_db).requeue_stale(1, s.max_attempts))
PY
.venv/bin/python -m ocr_batch status

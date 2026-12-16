#!/usr/bin/env bash
set -euo pipefail
ROOT="${ROOT:-$HOME/CHARGE_SHEET_OCR}"
cd "$ROOT"
export BATCH_DATA_DIR="$ROOT/data/batch"
export BATCH_OUTPUT_DIR="$ROOT/output/batch"
PY="$ROOT/.venv/bin/python"

echo "=== processes ==="
pgrep -af 'python -m ocr_batch' || echo none

for i in 1 2 3 4 5 6; do
  echo
  echo "=== sample $i $(date -Is) ==="
  "$PY" -m ocr_batch status || true
  echo "-- ir-1 (new lines interest) --"
  grep -E 'standard_ir|circuit|HTTP 500|HTTP 400|ocr done|ocr failed|done |failed |unsupported' \
    "$ROOT/data/batch/logs/ir-1.log" 2>/dev/null | tail -n 12 || true
  echo "-- cs-1 --"
  grep -E 'ocr done|ocr failed|done |failed ' \
    "$ROOT/data/batch/logs/cs-1.log" 2>/dev/null | tail -n 8 || true
  sleep 30
done

echo
echo "=== report snapshot ==="
"$PY" -m ocr_batch report 2>&1 | head -80

echo
echo "=== VLM / ollama recent ==="
tail -n 25 /home/tgeagle/ollama/serve.log 2>/dev/null | grep -E 'GIN|error|500|200|chat/completions' || true
curl -sS --max-time 3 http://127.0.0.1:11434/api/ps || true
echo

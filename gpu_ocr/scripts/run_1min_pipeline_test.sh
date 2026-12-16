#!/usr/bin/env bash
# Start prod pipeline briefly (~60s), then stop and print status.
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin:$PATH
ROOT="${ROOT:-$HOME/CHARGE_SHEET_OCR}"
cd "$ROOT"
SCRIPTS="$ROOT/gpu_ocr/scripts"

# Normalize CRLF if copied from Windows
for f in "$SCRIPTS/start_prod_pipeline.sh" "$SCRIPTS/stop_prod.sh"; do
  if [[ -f "$f" ]]; then
    tr -d '\r' < "$f" > /tmp/"$(basename "$f")"
    chmod +x /tmp/"$(basename "$f")"
  fi
done

echo "=== VLM env (non-secret) ==="
grep -E '^(LLM_BASE_URL|VLM_BASE_URL|LLM_MODEL|VLM_MODEL|BATCH_IR_USE_VLM|BATCH_CS_USE_VLM|VLM_ENABLED|LLM_ENABLED)=' "$ROOT/.env.batch" || true

echo "=== vLLM check ==="
curl -sS -m 5 http://127.0.0.1:8081/v1/models | head -c 200; echo

echo "=== status before ==="
.venv/bin/python -m ocr_batch status || true

echo "=== start pipeline ==="
bash /tmp/start_prod_pipeline.sh

echo "=== run for 60s ==="
sleep 60

echo "=== stop pipeline ==="
bash /tmp/stop_prod.sh

echo "=== status after ==="
.venv/bin/python -m ocr_batch status || true

echo "=== recent run log ==="
tail -n 80 "$ROOT/logs/batch_run_prod.log" || true

echo "=== recent worker hints ==="
grep -E 'VLM|vllm|8081|ERROR|completed|failed|done|ok' "$ROOT/logs/batch_run_prod.log" 2>/dev/null | tail -40 || true

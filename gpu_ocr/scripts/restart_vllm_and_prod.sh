#!/usr/bin/env bash
# Bump vLLM concurrency, then restart batch with more CS workers.
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin:$PATH
ROOT="${ROOT:-$HOME/CHARGE_SHEET_OCR}"
cd "$ROOT"
SCRIPTS="$ROOT/gpu_ocr/scripts"
LOG="$ROOT/logs"

normalize() {
  local src="$1" dest="$2"
  tr -d '\r' < "$src" > "$dest"
  chmod +x "$dest"
}

normalize "$SCRIPTS/stop_prod.sh" /tmp/stop_prod.sh
normalize "$SCRIPTS/start_vllm_nanonets.sh" /tmp/start_vllm_nanonets.sh
normalize "$SCRIPTS/start_prod_pipeline.sh" /tmp/start_prod_pipeline.sh

echo "=== stop batch ==="
bash /tmp/stop_prod.sh || true

echo "=== stop vLLM on :8081 ==="
if [[ -f "$LOG/vllm_nanonets.pid" ]]; then
  old="$(cat "$LOG/vllm_nanonets.pid" || true)"
  if [[ -n "${old:-}" ]]; then
    kill "$old" 2>/dev/null || true
    # engine child
    pkill -f 'VLLM::EngineCore' 2>/dev/null || true
    pkill -f 'vllm serve nanonets' 2>/dev/null || true
  fi
  rm -f "$LOG/vllm_nanonets.pid"
fi
# wait for port free
for i in $(seq 1 30); do
  if ! ss -lnt | awk '$4 ~ /:8081$/ {found=1} END{exit !found}'; then
    break
  fi
  sleep 1
done

echo "=== start vLLM (max_num_seqs=12) ==="
bash /tmp/start_vllm_nanonets.sh

echo "=== wait /v1/models ==="
ok=0
for i in $(seq 1 90); do
  if curl -sf -m 3 http://127.0.0.1:8081/v1/models >/dev/null; then
    ok=1
    break
  fi
  sleep 2
done
if [[ "$ok" -ne 1 ]]; then
  echo "vLLM did not become ready" >&2
  tail -n 40 "$LOG/vllm_nanonets.log" || true
  exit 1
fi
curl -sS -m 5 http://127.0.0.1:8081/v1/models | head -c 200; echo

echo "=== start prod (CS workers=6) ==="
bash /tmp/start_prod_pipeline.sh
.venv/bin/python -m ocr_batch status || true

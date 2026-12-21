#!/usr/bin/env bash
# Production batch on dopams-gpu: doctor -> manifest -> run (background) -> status samples.
set -euo pipefail
ROOT="${ROOT:-$HOME/CHARGE_SHEET_OCR}"
cd "$ROOT"
PY="$ROOT/.venv/bin/python"
export BATCH_DATA_DIR="$ROOT/data/batch"
export BATCH_OUTPUT_DIR="$ROOT/output/batch"
export BATCH_IR_PYTHON="$PY"
export CS_WORKER_PYTHON="$PY"
mkdir -p "$BATCH_DATA_DIR" "$BATCH_OUTPUT_DIR" "$ROOT/logs"

# Ensure .env.batch exists (ocr_batch loads it); merge from .env if needed.
if [[ ! -f "$ROOT/.env.batch" ]]; then
  echo "creating .env.batch from .env + batch defaults"
  cp "$ROOT/.env" "$ROOT/.env.batch"
fi

# Absolute paths + interpreters (critical for CS workers)
python3 - "$ROOT/.env.batch" "$BATCH_DATA_DIR" "$BATCH_OUTPUT_DIR" "$PY" <<'PY'
import pathlib, sys
path = pathlib.Path(sys.argv[1])
updates = {
    "BATCH_DATA_DIR": sys.argv[2],
    "BATCH_OUTPUT_DIR": sys.argv[3],
    "BATCH_IR_PYTHON": sys.argv[4],
    "CS_WORKER_PYTHON": sys.argv[4],
    "BATCH_IR_WORKERS": "6",  # GPU host has ~16 cores / high idle; vLLM max_num_seqs=12
    "BATCH_CS_WORKERS": "6",
    "BATCH_AUTO_PERSIST": "yes",
    "BATCH_ALLOW_DB_WRITES": "yes",
    "BATCH_IR_USE_VLM": "true",
    "BATCH_CS_USE_VLM": "true",
    "OCR_REMOTE_URL": "http://127.0.0.1:8780",
    "LLM_BASE_URL": "http://127.0.0.1:8081/v1",
    "VLM_BASE_URL": "http://127.0.0.1:8081/v1",
    "LLM_MODEL": "nanonets/Nanonets-OCR2-3B",
    "VLM_MODEL": "nanonets/Nanonets-OCR2-3B",
    "LLM_ENABLED": "true",
    "VLM_ENABLED": "true",
    "LLM_ALLOW_EXTERNAL": "false",
    "IR_STANDARD_ENABLED": "true",
    "VLM_TRANSCRIBE_ENGINE": "nanonets",
    "VLM_FALLBACK_ENGINE": "paddleocr",
    "OCR_LANG": "en,hi,te",
}
text = path.read_text(encoding="utf-8") if path.exists() else ""
lines = text.splitlines()
keys_seen = set()
out = []
for line in lines:
    if "=" in line and not line.strip().startswith("#"):
        k = line.split("=", 1)[0].strip()
        if k in updates:
            out.append(f"{k}={updates[k]}")
            keys_seen.add(k)
            continue
    out.append(line)
for k, v in updates.items():
    if k not in keys_seen:
        out.append(f"{k}={v}")
path.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")
print("patched", path)
PY

echo "=== doctor ==="
"$PY" -m ocr_batch doctor 2>&1 | tee "$ROOT/logs/doctor_prod.txt"
if ! grep -q "READY" "$ROOT/logs/doctor_prod.txt" && grep -q "NOT READY" "$ROOT/logs/doctor_prod.txt"; then
  echo "doctor NOT READY — aborting run"
  exit 1
fi

echo "=== manifest ==="
"$PY" -m ocr_batch manifest 2>&1 | tee "$ROOT/logs/manifest_prod.txt"

echo "=== status before run ==="
"$PY" -m ocr_batch status 2>&1 | tee "$ROOT/logs/status_before.txt" || true

echo "=== starting run (nohup) ==="
# Stop any stale runner
pkill -f 'python -m ocr_batch run' 2>/dev/null || true
pkill -f 'ocr_batch.ir_worker' 2>/dev/null || true
pkill -f 'ocr_batch.cs_worker' 2>/dev/null || true
sleep 1

nohup "$PY" -m ocr_batch run --ir-workers 6 --cs-workers 6 \
  > "$ROOT/logs/batch_run_prod.log" 2>&1 &
echo $! > "$ROOT/logs/batch_run_prod.pid"
echo "PID $(cat "$ROOT/logs/batch_run_prod.pid")"
sleep 5
"$PY" -m ocr_batch status || true
tail -n 40 "$ROOT/logs/batch_run_prod.log" || true

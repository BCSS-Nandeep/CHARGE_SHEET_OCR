#!/usr/bin/env bash
# Point CHARGE_SHEET_OCR .env / .env.batch at official vLLM Nanonets on :8081.
# Usage:
#   MODE=remote bash patch_envs_vllm_vlm.sh   # etl → http://192.168.103.10:8081/v1
#   MODE=local  bash patch_envs_vllm_vlm.sh   # gpu  → http://127.0.0.1:8081/v1
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin:$PATH

MODE="${MODE:-remote}"
ROOT="${ROOT:-$HOME/CHARGE_SHEET_OCR}"
MODEL_ID="${MODEL_ID:-nanonets/Nanonets-OCR2-3B}"

if [[ "$MODE" == "local" ]]; then
  VLM_URL="http://127.0.0.1:8081/v1"
  LLM_ALLOW=false
else
  VLM_URL="http://192.168.103.10:8081/v1"
  LLM_ALLOW=true
fi

upsert() {
  local file="$1" key="$2" val="$3"
  python3 - "$file" "$key" "$val" <<'PY'
import pathlib, sys
path, key, val = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3]
text = path.read_text(encoding="utf-8") if path.exists() else ""
lines = text.splitlines()
out, found = [], False
for line in lines:
    if line.startswith(key + "=") or line.startswith("# " + key + "=") or line.startswith("#" + key + "="):
        if not found:
            out.append(f"{key}={val}")
            found = True
        continue
    out.append(line)
if not found:
    out.append(f"{key}={val}")
path.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")
print(f"  {path}: {key}={val}")
PY
}

patch_file() {
  local f="$1"
  [[ -f "$f" ]] || { echo "skip missing $f"; return 0; }
  echo "patching $f"
  upsert "$f" LLM_BASE_URL "$VLM_URL"
  upsert "$f" LLM_MODEL "$MODEL_ID"
  upsert "$f" LLM_ENABLED true
  upsert "$f" LLM_ALLOW_EXTERNAL "$LLM_ALLOW"
  upsert "$f" IR_STANDARD_ENABLED true
  upsert "$f" VLM_ENABLED true
  upsert "$f" VLM_BASE_URL "$VLM_URL"
  upsert "$f" VLM_MODEL "$MODEL_ID"
  upsert "$f" VLM_TRANSCRIBE_ENGINE nanonets
  upsert "$f" VLM_FALLBACK_ENGINE paddleocr
  upsert "$f" BATCH_IR_USE_VLM true
  upsert "$f" BATCH_CS_USE_VLM true
}

patch_file "$ROOT/.env"
patch_file "$ROOT/.env.batch"
patch_file "$ROOT/vendor/charge_sheet_ocr/.env"

echo "--- verify ---"
grep -E '^(LLM_|VLM_|BATCH_.*VLM|IR_STANDARD)' "$ROOT/.env" "$ROOT/.env.batch" 2>/dev/null \
  | sed -E 's/(TOKEN|KEY|PASSWORD|SECRET)=.*/\1=***/' || true

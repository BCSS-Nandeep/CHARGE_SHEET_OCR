#!/usr/bin/env bash
set -euo pipefail
ROOT="${ROOT:-$HOME/CHARGE_SHEET_OCR}"
cd "$ROOT"
PY="$ROOT/.venv/bin/python"
export BATCH_DATA_DIR="$ROOT/data/batch"
export BATCH_OUTPUT_DIR="$ROOT/output/batch"

echo "=== PID ==="
cat "$ROOT/logs/batch_run_prod.pid" 2>/dev/null || true
pgrep -af 'ocr_batch run|ir_worker|cs_worker' | head -20 || true

for i in 1 2 3 4 5 6; do
  echo
  echo "=== sample $i $(date -Is) ==="
  "$PY" -m ocr_batch status || true
  sleep 30
done

echo
echo "=== report ==="
"$PY" -m ocr_batch report 2>&1 | head -120 || true

echo
echo "=== run log tail ==="
tail -n 80 "$ROOT/logs/batch_run_prod.log" || true

echo
echo "=== worker log tails (errors / VLM / remote) ==="
for f in "$ROOT"/data/batch/logs/*.log; do
  [[ -f "$f" ]] || continue
  echo "--- $(basename "$f") ---"
  grep -iE 'error|fail|vlm|nanonets|remote|8780|11434|reject|gate|HTTP|traceback' "$f" | tail -n 25 || true
done

echo
echo "=== recent result.json samples ==="
find "$ROOT/output/batch" -name result.json -mmin -15 2>/dev/null | head -8 | while read -r r; do
  echo "-- $r"
  python3 -c "
import json,sys
p=sys.argv[1]
d=json.load(open(p,encoding='utf-8'))
keys=list(d.keys())[:12]
print('keys', keys)
for k in ('status','outcome','kind','doc_type','error','warnings','ir_confidence','ocr_engine','engine'):
  if k in d: print(k, d.get(k))
# nested common paths
for path in (('meta','ocr_engine'),('summary','ocr_engine'),('result','status')):
  cur=d
  ok=True
  for part in path:
    if isinstance(cur,dict) and part in cur: cur=cur[part]
    else: ok=False; break
  if ok: print('.'.join(path), cur)
" "$r" 2>/dev/null || true
done

#!/usr/bin/env bash
# Batch OCR of every interrogation report and charge sheet listed in the database (read-only). Linux / macOS.
#   ./run_batch.sh doctor [--deep]      check this machine first
#   ./run_batch.sh manifest [--limit N] queue the files
#   ./run_batch.sh run                  process (resumable; Ctrl+C stops cleanly). Use tmux / nohup to keep it running.
#   ./run_batch.sh status | report | retry-failed
# Uses $BATCH_PYTHON, else the CHARGE_SHEET_OCR environment, else .venv, else python3 on PATH.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
py=""
for cand in "${BATCH_PYTHON:-}" "$here/vendor/charge_sheet_ocr/.venv/bin/python" "$here/../CHARGE_SHEET_OCR/.venv/bin/python" "$here/.venv/bin/python"; do
  if [ -n "$cand" ] && [ -x "$cand" ]; then py="$cand"; break; fi
done
py="${py:-python3}"
cd "$here"
exec "$py" -m ocr_batch "$@"

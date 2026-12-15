#!/usr/bin/env bash
set -euo pipefail
set -a
# shellcheck disable=SC1090
. "$HOME/CHARGE_SHEET_OCR/.env"
set +a
curl -sS -m 180 \
  -H "Authorization: Bearer ${OCR_SERVICE_TOKEN}" \
  -F "file=@/tmp/ocr_smoke.png" \
  -F "lang=en" \
  "${OCR_REMOTE_URL}/v1/ocr/recognize"
echo

#!/usr/bin/env bash
# Run on dopams-gpu from repo root: bash gpu_ocr/scripts/bootstrap_gpu.sh
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"

python3 -m venv gpu_ocr/.venv
gpu_ocr/.venv/bin/pip install -U pip
gpu_ocr/.venv/bin/pip install -r gpu_ocr/requirements.txt

PYVER=$(gpu_ocr/.venv/bin/python -c 'import sys; print("%d.%d" % sys.version_info[:2])')
PTH="gpu_ocr/.venv/lib/python${PYVER}/site-packages/data_venv_ocr.pth"
echo "/data/venv-ocr/lib/python${PYVER}/site-packages" > "$PTH"
echo "wrote $PTH"

gpu_ocr/.venv/bin/python -c 'import paddleocr, fastapi; print("imports ok")'

if [[ ! -f gpu_ocr/.env ]]; then
  TOKEN=$(openssl rand -hex 24)
  cat > gpu_ocr/.env <<EOF
OCR_LANG=en,hi,te
OCR_SERVICE_TOKEN=${TOKEN}
OCR_SERVICE_HOST=0.0.0.0
OCR_SERVICE_PORT=8780
EOF
  echo "created gpu_ocr/.env (token generated)"
else
  echo "gpu_ocr/.env already exists — leaving token unchanged"
fi

echo "bootstrap done"

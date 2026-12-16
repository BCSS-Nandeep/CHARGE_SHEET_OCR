#!/usr/bin/env bash
# Dedicated vLLM env for Nanonets-OCR2-3B on :8081 (does not touch Ollama/qwen3).
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin:$PATH
export HF_HOME="${HF_HOME:-/data/models/hf}"
export VLLM_DIR="${VLLM_DIR:-/data/venv-vllm}"
export MODEL_ID="${MODEL_ID:-nanonets/Nanonets-OCR2-3B}"
export PORT="${PORT:-8081}"
mkdir -p "$HF_HOME" /data/work /home/tgeagle/CHARGE_SHEET_OCR/logs

if [[ ! -x "$VLLM_DIR/bin/python" ]]; then
  echo "=== creating $VLLM_DIR ==="
  /usr/bin/python3 -m venv "$VLLM_DIR"
fi
# shellcheck disable=SC1091
source "$VLLM_DIR/bin/activate"
python -m pip install -U pip wheel setuptools

echo "=== installing vllm (may take several minutes) ==="
# Prefer a current CUDA build that can run on this Blackwell GPU.
# If Qwen2.5-VL decode regresses, pin later after smoke.
python -m pip install "vllm" "huggingface_hub[cli]"

echo "=== download model $MODEL_ID ==="
python - <<PY
from huggingface_hub import snapshot_download
import os
path = snapshot_download(
    repo_id=os.environ.get("MODEL_ID", "nanonets/Nanonets-OCR2-3B"),
    cache_dir=os.environ.get("HF_HOME", "/data/models/hf"),
)
print("model_path", path)
PY

python -c 'import vllm, torch; print("vllm", vllm.__version__); print("torch", torch.__version__, "cuda", torch.cuda.is_available())'
echo "bootstrap done"

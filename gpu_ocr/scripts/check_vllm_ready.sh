#!/usr/bin/env bash
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin:$PATH
echo "=== ollama models (must keep qwen3 only) ==="
OLLAMA_HOST=127.0.0.1:11434 /home/tgeagle/ollama/bin/ollama list || true
echo "=== ports ==="
ss -lntp | grep -E '8081|11434|8780|8771|8772' || true
echo "=== disk ==="
df -h /data /home/tgeagle | head -5
echo "=== gpu ==="
nvidia-smi --query-gpu=name,memory.used,memory.free --format=csv,noheader
echo "=== python venvs ==="
for py in /data/venv/bin/python /data/venv-ocr/bin/python /home/tgeagle/CHARGE_SHEET_OCR/.venv/bin/python; do
  if [[ -x "$py" ]]; then
    echo "-- $py"
    "$py" -c 'import sys; print(sys.version)'
    "$py" -c 'import vllm; print("vllm", vllm.__version__)' 2>&1 | head -2 || echo "no vllm"
    "$py" -c 'import torch; print("torch", torch.__version__, "cuda", torch.cuda.is_available())' 2>&1 | head -2 || true
  fi
done
echo "=== hf cache / models ==="
ls /data/models 2>/dev/null | head -20 || true
ls /home/tgeagle/.cache/huggingface/hub 2>/dev/null | head -20 || true
echo "=== huggingface-cli ==="
command -v huggingface-cli || true

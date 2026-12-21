#!/usr/bin/env bash
# Start official vLLM OpenAI server for Nanonets-OCR2-3B on :8081.
# Does not touch Ollama (qwen3 on :11434).
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:$PATH
export HF_HOME="${HF_HOME:-/data/models/hf}"
export VLLM_DIR="${VLLM_DIR:-/data/venv-vllm}"
export MODEL_ID="${MODEL_ID:-nanonets/Nanonets-OCR2-3B}"
export HOST="${HOST:-0.0.0.0}"
export PORT="${PORT:-8081}"
export CUDA_VISIBLE_DEVICES="${CUDA_VISIBLE_DEVICES:-0}"
LOG_DIR="${LOG_DIR:-/home/tgeagle/CHARGE_SHEET_OCR/logs}"
PID_FILE="${PID_FILE:-$LOG_DIR/vllm_nanonets.pid}"
LOG_FILE="${LOG_FILE:-$LOG_DIR/vllm_nanonets.log}"
mkdir -p "$LOG_DIR"

if [[ ! -x "$VLLM_DIR/bin/vllm" ]]; then
  echo "missing $VLLM_DIR/bin/vllm — run bootstrap_vllm_nanonets.sh first" >&2
  exit 1
fi

if ss -lnt | awk -v p=":$PORT" '$4 ~ p"$" {found=1} END{exit !found}'; then
  echo "port $PORT already listening — refuse to start second vLLM"
  ss -lntp | grep ":$PORT" || true
  exit 0
fi

if [[ -f "$PID_FILE" ]]; then
  old="$(cat "$PID_FILE" || true)"
  if [[ -n "${old:-}" ]] && kill -0 "$old" 2>/dev/null; then
    echo "vLLM already running pid=$old"
    exit 0
  fi
  rm -f "$PID_FILE"
fi

# shellcheck disable=SC1091
source "$VLLM_DIR/bin/activate"

# Conservative defaults for shared GPU with Paddle OCR / other services.
# Blackwell (sm_120): FA2 bundled PTX can hit cudaErrorUnsupportedPtxVersion —
# prefer TORCH_SDPA + enforce-eager; OCR pipeline needs images only (no video).
MAX_MODEL_LEN="${MAX_MODEL_LEN:-8192}"
# KV cache was ~1% at 4 seqs; raise util slightly for more concurrent CS/IR VLM calls.
GPU_MEM_UTIL="${GPU_MEM_UTIL:-0.40}"
MAX_NUM_SEQS="${MAX_NUM_SEQS:-12}"
export VLLM_ATTENTION_BACKEND="${VLLM_ATTENTION_BACKEND:-TORCH_SDPA}"

echo "starting vLLM $MODEL_ID on ${HOST}:${PORT} backend=$VLLM_ATTENTION_BACKEND"
nohup "$VLLM_DIR/bin/vllm" serve "$MODEL_ID" \
  --host "$HOST" \
  --port "$PORT" \
  --dtype auto \
  --max-model-len "$MAX_MODEL_LEN" \
  --gpu-memory-utilization "$GPU_MEM_UTIL" \
  --max-num-seqs "$MAX_NUM_SEQS" \
  --trust-remote-code \
  --enforce-eager \
  --attention-backend TRITON_ATTN \
  --mm-encoder-attn-backend TORCH_SDPA \
  --limit-mm-per-prompt '{"image":4,"video":0}' \
  >"$LOG_FILE" 2>&1 &
echo $! >"$PID_FILE"
echo "pid=$(cat "$PID_FILE") log=$LOG_FILE"
echo "wait for /v1/models then smoke with check_vllm_ready.sh"

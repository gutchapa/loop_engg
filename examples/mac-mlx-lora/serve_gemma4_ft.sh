#!/bin/bash
# OpenAI-compatible server for fine-tuned Gemma 4 (MLX + LoRA) — Pi local-gemma4-ft
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1
export MODEL_PATH="${MODEL_PATH:-/Users/gutchapa/models/backups/gemma-4-E4B-it-4bit-pre-dpo-20260711}"
export ADAPTER_PATH="${ADAPTER_PATH:-/Users/gutchapa/gemma4-rl-work/gemma4_grpo_adapters}"
export HOST="${HOST:-127.0.0.1}"
export PORT="${PORT:-8088}"
LOG="${LOG:-/Users/gutchapa/gemma4-rl-work/gemma4_ft_server.log}"

echo "[$(date)] serve_openai_ft model=$MODEL_PATH adapter=$ADAPTER_PATH port=$PORT" >>"$LOG"
exec /opt/homebrew/bin/python3.11 /Users/gutchapa/gemma4-rl-work/serve_openai_ft.py \
  --host "$HOST" --port "$PORT" >>"$LOG" 2>&1

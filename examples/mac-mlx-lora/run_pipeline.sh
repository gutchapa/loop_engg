#!/bin/bash
set -euo pipefail
export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1
export HF_DATASETS_OFFLINE=1
export TOKENIZERS_PARALLELISM=false
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

cd /Users/gutchapa/gemma4-rl-work

echo "===== FULLER DPO start $(date) ====="
/opt/homebrew/bin/python3.11 -u ./gemma4_dpo_train.py
echo "===== FULLER DPO end $(date) exit:$? ====="

echo "===== FULLER GRPO start $(date) ====="
/opt/homebrew/bin/python3.11 -u ./gemma4_grpo_train.py
echo "===== FULLER GRPO end $(date) exit:$? ====="

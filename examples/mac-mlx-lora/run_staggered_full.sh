#!/bin/bash
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1
export HF_DATASETS_OFFLINE=1
export TOKENIZERS_PARALLELISM=false
cd /Users/gutchapa/gemma4-rl-work
echo "===== STAGGERED FULL $(date) =====" | tee -a staggered_full.log
exec /opt/homebrew/bin/python3.11 -u ./gemma4_staggered_full.py

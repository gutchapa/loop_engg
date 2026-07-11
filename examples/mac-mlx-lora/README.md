# Mac MLX LoRA — Gemma 4 E4B DPO → GRPO

Fine-tune and serve **Gemma 4 E4B (MLX 4-bit)** on Apple Silicon (tested: **Mac mini M4, 16 GB**) using:

1. **DPO** (preference pairs from Intel Orca DPO)
2. **GRPO** (synthetic math + format rewards)
3. **Staggered full training** (200 DPO steps + 20 GRPO steps in stages)
4. **OpenAI-compatible local server** for [Pi](https://github.com/) / any OpenAI client
5. **Observability bench** (latency, t/s, code-debug probe)

## Scripts (this directory)

| File | Purpose |
|------|---------|
| `gemma4_dpo_train.py` | Standalone DPO LoRA train |
| `gemma4_grpo_train.py` | Standalone GRPO LoRA train |
| `gemma4_staggered_full.py` | **Full** DPO 200 + GRPO 20 in memory-safe stages |
| `run_staggered_full.sh` | Launcher for staggered full train |
| `run_pipeline.sh` | Launcher for single-shot DPO then GRPO |
| `serve_openai_ft.py` | OpenAI `/v1/chat/completions` server (Pi-compatible SSE) |
| `serve_gemma4_ft.sh` | Shell wrapper for the server |
| `bench_ft_model.py` | Latency / throughput / debug metrics |
| `GEMMA4_FT_REPORT.md` | Full training report + HF publish notes |
| `OBSERVABILITY_METRICS.md` | Post-train metrics snapshot |

## Local paths used by default

These match the machine used for the original run; edit or override via env:

| Env / path | Default |
|------------|---------|
| Base model | `~/models/backups/gemma-4-E4B-it-4bit-pre-dpo-20260711` |
| DPO adapters | `~/gemma4-rl-work/gemma4_dpo_adapters` |
| GRPO adapters (served) | `~/gemma4-rl-work/gemma4_grpo_adapters` |
| Server port | `8088` |

## Quick start

```bash
# deps (example)
uv pip install mlx-tune mlx-vlm mlx-lm datasets fastapi uvicorn

# full staggered train (16GB-friendly)
./run_staggered_full.sh

# serve for Pi / OpenAI clients
ADAPTER_PATH=~/gemma4-rl-work/gemma4_grpo_adapters \
  python3.11 serve_openai_ft.py --host 127.0.0.1 --port 8088

# bench
python3.11 -u bench_ft_model.py
```

## Pi integration

Provider: `local-gemma4-ft`  
Model id: **`gemma4-e4b-ft`** (single model)  
Base URL: `http://127.0.0.1:8088/v1`

See `GEMMA4_FT_REPORT.md` for full details, limitations, and HF publish guidance.

## License notes

- Base: Google Gemma license / acceptable use  
- Preference data: Intel Orca DPO pairs — follow dataset terms  
- Scripts: same as parent repo (`LICENSE`) unless noted otherwise  
- Adapter weights are **not** committed here (large; train locally or release on HF separately)

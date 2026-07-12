# Mac MLX LoRA — Gemma 4 E4B DPO → GRPO

Fine-tune and serve **Gemma 4 E4B (MLX 4-bit)** on Apple Silicon (tested: **Mac mini M4, 16 GB**) using:

1. **DPO** (preference pairs from Intel Orca DPO)  
2. **GRPO** (synthetic math + format rewards)  
3. **Staggered full training** (200 DPO steps + 20 GRPO steps in stages)  
4. **OpenAI-compatible local server** for Pi / any OpenAI client (hardened for agent loops)  
5. **Observability benches** (latency, t/s, agent-loop smoke)

**Branch:** `Mac-MLX-LoRA` on `loop_engg`.

## Scripts (this directory)

| File | Purpose |
|------|---------|
| `gemma4_dpo_train.py` | Standalone DPO LoRA train |
| `gemma4_grpo_train.py` | Standalone GRPO LoRA train |
| `gemma4_staggered_full.py` | **Full** DPO 200 + GRPO 20 in memory-safe stages |
| `run_staggered_full.sh` | Launcher for staggered full train |
| `run_pipeline.sh` | Launcher for single-shot DPO then GRPO |
| `serve_openai_ft.py` | OpenAI `/v1/chat/completions` (Pi SSE + tool guards + loop-breaker) |
| `serve_gemma4_ft.sh` | Shell wrapper for the server (LaunchAgent) |
| `bench_ft_model.py` | Latency / throughput / debug metrics |
| `bench_agent_loop.py` | Multi-file tool + answer + overflow smoke |
| `GEMMA4_FT_REPORT.md` | Full training report + HF publish notes |
| `OBSERVABILITY_METRICS.md` | Post-train + agent-loop metrics snapshot |
| `AGENT_LOOP_HARDENING_PLAN.md` | Harness plan status + **next GRPO agent-loop train plan** |

## Local paths used by default

| Env / path | Default |
|------------|---------|
| Base model | `~/models/backups/gemma-4-E4B-it-4bit-pre-dpo-20260711` |
| DPO adapters | `~/gemma4-rl-work/gemma4_dpo_adapters` |
| GRPO adapters (served) | `~/gemma4-rl-work/gemma4_grpo_adapters` |
| Server port | `8088` |
| Model id for clients | **`gemma4-e4b-ft`** |

## Quick start

```bash
# deps (example)
uv pip install mlx-tune mlx-vlm mlx-lm datasets fastapi uvicorn

# full staggered train (16GB-friendly)
./run_staggered_full.sh

# serve for Pi (or rely on LaunchAgent ai.local.gemma4-ft)
ADAPTER_PATH=~/gemma4-rl-work/gemma4_grpo_adapters \
  python3.11 serve_openai_ft.py --host 127.0.0.1 --port 8088

# benches
python3.11 -u bench_ft_model.py
python3.11 bench_agent_loop.py   # needs server ready
```

## Pi integration

| Setting | Value |
|---------|--------|
| Provider | `local-gemma4-ft` |
| Model id | `gemma4-e4b-ft` |
| Base URL | `http://127.0.0.1:8088/v1` |
| contextWindow | **4096** (must match server) |
| maxTokens | **1024** |
| Compaction | keepRecent **2500**, reserve **1024** |

User workflow: start **Pi only** — FT server is LaunchAgent-managed (`RunAtLoad` + `KeepAlive`).  
Health: `curl -s http://127.0.0.1:8088/health` → `"status":"ready"`.

### Server hardening (summary)

- Honest 4k context + truncation  
- Tool-call SSE (`finish_reason: tool_calls`)  
- Generic latest-user path/extension intent  
- Path normalize + no re-read of successful basenames (loop-breaker)  
- Busy lock; no multi-thread MLX generate  

See `AGENT_LOOP_HARDENING_PLAN.md` for full status and **next training phase** (agent-loop dataset → short GRPO → re-bench).

## License notes

- Base: Google Gemma license / acceptable use  
- Preference data: Intel Orca DPO pairs — follow dataset terms  
- Scripts: same as parent repo (`LICENSE`) unless noted otherwise  
- Adapter weights are **not** committed here (large; train locally or release on HF separately)

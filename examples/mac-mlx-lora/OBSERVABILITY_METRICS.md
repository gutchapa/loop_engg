# Observability Metrics — Gemma 4 E4B FT (post full staggered train)

**Date:** 2026-07-12  
**Hardware:** Apple Mac mini M4 · 16 GB unified memory  
**Adapters under test:** `~/gemma4-rl-work/gemma4_grpo_adapters/`  
(from **full staggered** pipeline: DPO 200 pairs / 200 steps + GRPO 20 steps)  
**Base:** `~/models/backups/gemma-4-E4B-it-4bit-pre-dpo-20260711/`  
**Bench script:** `~/gemma4-rl-work/bench_ft_model.py`  
**Raw JSON:** `~/gemma4-rl-work/bench_results.json` · stamped copy `bench_results_full.json`  
**Log:** `~/gemma4-rl-work/bench_ft_model.log`

---

## Method

1. Stopped local OpenAI FT server (free RAM).  
2. Loaded base + LoRA structure (r=8) + **GRPO** adapter weights via mlx-tune `FastVisionModel`.  
3. Warmup generate.  
4. Three speed prompts (short / format-math / medium explanation).  
5. Long **debug** prompt: feed DPO + GRPO training scripts; request structured review.  
6. Metrics: wall time, estimated completion tokens (tokenizer encode), tokens/s.

### Caveat — TTFT

`stream_generate` failed on this wrapper (`object of type 'int' has no len()`), so generation used non-stream `generate()`.  

**Reported TTFT = full completion time** (true first-token latency is ≤ this value; for multi-token answers it is an upper bound / not true TTFT).

---

## Aggregate metrics

| Metric | Value |
|--------|------:|
| Model load time | **20.55 s** |
| TTFT min (short “Ready”) | **0.29 s** |
| TTFT mean (3 speed runs) | **1.98 s** |
| Tokens/s mean (3 speed runs) | **12.1 t/s** |
| Tokens/s max (medium gen) | **21.42 t/s** |
| Debug long gen | **15.72 t/s** · 700 tokens · **44.5 s** |

---

## Speed / quality runs

| # | Prompt | max_tokens | Tokens | Total (s) | t/s | Output (preview) | Notes |
|---|--------|------------|-------:|----------:|----:|------------------|--------|
| 1 | Reply with exactly one word: ready | 16 | 1 | **0.290** | 3.44 | `Ready` | Instruction OK |
| 2 | What is 17*19? … `<answer>` tags | 64 | 9 | **0.786** | **11.45** | `<answer>323</answer>` | **Correct** |
| 3 | 3 short bullets: what is LoRA | 128 | 104 | **4.855** | **21.42** | Coherent LoRA explanation | Strong |

### Run 3 full preview (LoRA bullets)

> Here are three short bullet points explaining LoRA fine-tuning:  
> * **Efficient Adaptation:** It adapts a large, pre-trained model to a new task or domain without retraining the entire massive model.  
> * **Low-Rank Updates:** It injects and only trains a small number of trainable parameters (adapters) into the original model's weights.  
> * **Resource Saving:** This makes fine-tuning significantly faste…

---

## Debug / observability quality (training scripts)

**Task:** Act as senior Python debugging engineer; review `gemma4_dpo_train.py` + `gemma4_grpo_train.py` for crashes, 16GB risks, concrete fixes.

| Metric | Value |
|--------|------:|
| Completion tokens (est.) | 700 (hit max_tokens cap — truncated) |
| Total time | 44.52 s |
| Throughput | 15.72 t/s |

### What the model covered well

| Theme | Covered? |
|-------|----------|
| Metal / OOM risk on 16GB | ✅ |
| `install_gemma4_logits_patch` / logits proxy | ✅ |
| `precompute_ref_logprobs=False` | ✅ |
| `mx.clear_cache()` timing | ✅ |
| Batch size 1 tradeoffs | ✅ |
| `MAX_SEQ` / activation memory | ✅ |
| Structured Critical / Performance / Fixes | ✅ |
| Both DPO + GRPO script names | ✅ (output truncated mid-fixes table) |

### Gaps (honest)

- Generation **truncated** at 700 tokens — GRPO-specific freeze / `QuantizedMatmul::vjp` issues not fully reached.  
- Some wording still reflects earlier script comments (e.g. “MAX_STEPS=80”) rather than staggered 200.  
- Not a substitute for formal unit tests or human review of training code.

### Debug output (excerpt)

Full text in `bench_results_full.json` → `debug_bench.output`.

Summary of model’s review:

1. **Critical:** Metal OOM; logits shape via proxy; ref-model / memory pressure with `precompute_ref_logprobs=False`; cache clear after step may be too late.  
2. **Performance:** 16GB contention (model + LoRA + optimizer + activations); batch=1 is safe but slow; seq padding waste.  
3. **Fixes table:** Started concrete rows (OOM during forward → aggressive activation handling) before truncation.

---

## Comparison vs pre-full (light) bench

Earlier bench (light GRPO adapters, same harness):

| Metric | Pre-full (light) | Post-full (staggered) | Δ |
|--------|-----------------:|----------------------:|---|
| Load (s) | 21.3 | **20.6** | ~same |
| Short latency (s) | 0.27 | **0.29** | ~same |
| Math 17×19 | correct 323 | **correct 323** | same |
| Max t/s (med) | 19.3 | **21.4** | slight ↑ |
| Mean t/s | 11.2 | **12.1** | slight ↑ |
| Debug t/s | 14.5 | **15.7** | slight ↑ |
| Debug total (s) | 48.3 | **44.5** | slight ↓ |

**Takeaway:** Full staggered train did **not** hurt latency; small throughput gains (run-to-run variance possible). Quality signals (format math, LoRA explanation, structured debug) remain solid. DPO loss plateau during train still means **preference gains are unproven** without a preference win-rate study.

---

## Observability checklist (for future HF / CI)

| Check | Status |
|-------|--------|
| Load succeeds with `strict=False` + adapters | ✅ |
| Short instruction follow | ✅ |
| Math + `<answer>` format | ✅ |
| Medium explanatory generation | ✅ |
| Long technical/code review | ✅ (truncated) |
| True streaming TTFT | ❌ (stream_generate broken) |
| Base vs FT A/B preference set | ❌ not run |
| Soak / multi-turn crash test | ❌ not run |
| Memory peak during serve | partial (serve ~30–40% RAM) |

---

## How to re-run

```bash
# free GPU/RAM (stop Pi FT server first)
pkill -f serve_openai_ft.py || true

python3.11 -u ~/gemma4-rl-work/bench_ft_model.py \
  2>&1 | tee ~/gemma4-rl-work/bench_ft_model.log

# results
cat ~/gemma4-rl-work/bench_results.json
```

After bench, restart server for Pi:

```bash
python3.11 ~/gemma4-rl-work/serve_openai_ft.py --host 127.0.0.1 --port 8088
```

---

## Summary judgment

| Dimension | Post-full score (informal) |
|-----------|----------------------------|
| **Latency (short)** | Good (~0.3 s complete for 1 token) |
| **Throughput** | Usable **~12–21 t/s** on M4 16GB |
| **Format / math** | Strong on toy prompt |
| **Code/debug assist** | Good structure & domain awareness |
| **True observability (TTFT stream)** | Incomplete until stream fixed |
| **Publish readiness** | Metrics logged; still need A/B + formal evals |

*This run is the official post–staggered-full observability snapshot for HF model-card drafting.*

---

## Agent-loop hardening (2026-07-12, evening)

### Config alignment

| Knob | Value |
|------|------:|
| Pi `contextWindow` | **4096** (was 32768) |
| Pi `maxTokens` | **1024** (was 4096) |
| Pi compaction `keepRecentTokens` | **2500** (was 20000) |
| Pi compaction `reserveTokens` | **1024** (was 16384) |
| Server `MAX_SEQ_LENGTH` | **4096** |
| Server `TOOL_MAX_TOKENS` | **384** |
| Server tool-result cap | **6000** chars |
| Health | `busy`, `max_seq_length`, inflight, tool_max_tokens |

### Server features (serve_openai_ft.py)

- Prompt truncation to seq budget  
- Tool-turn vs answer-turn footers  
- Compact tool catalog; multi-path recovery from **latest user** only  
- **Generic** extension prefer/exclude (any types — not bank-specific)  
- Path normalize `/gutchapa/…` → `/Users/gutchapa/…`  
- **Loop-breaker:** do not re-read basenames already in successful tool results  
- SSE keepalives while waiting for model lock; serial MLX generate  
- LaunchAgent auto-start (user does not start FT when launching Pi)

### Observed Pi failure modes (logged)

| Mode | Cause | Mitigation |
|------|--------|------------|
| `Connection error` after restart | Cold load 20–70s | Bg load + wait; `"status":"ready"` |
| Wait-fluff / fake tools | Model | Tool format + recovery |
| Wrong file type after task switch | History + model | Latest-user intent guard |
| ENOENT loop on bank CSVs | Model uses `/gutchapa/`; guard re-forced both files | Path rewrite + already-have suppress |
| “Only one file provided” after dual read | Model confusion | Analyze-now nudge; no re-read |

### Bench

```bash
# server must be ready
curl -s http://127.0.0.1:8088/health

python3.11 bench_agent_loop.py
# turn A: tool_calls with read(s)
# turn B: analysis without wait-fluff
# overflow: truncated history still completes
```

**Plan (status + next train):** `AGENT_LOOP_HARDENING_PLAN.md`  

### Next train (not run yet)

Agent-loop dataset → short GRPO on adapters → re-bench.  
Harness is near ceiling; **model weights** still have headroom with targeted tool-loop data.

**Ops:** Prefer LaunchAgent; avoid kickstart mid-Pi session. Wait for `"status":"ready"`. Fresh Pi session after task switches.

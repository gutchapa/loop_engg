# Gemma 4 E4B MLX — DPO → GRPO Fine-Tune Report

**Status:** Training complete (staggered full run) · Local inference server + Pi integration ready · **Not yet validated for HF publish**

| Field | Value |
|--------|--------|
| **Project dir** | `~/gemma4-rl-work/` |
| **Date (train)** | 2026-07-12 |
| **Hardware** | Apple Mac mini **M4**, **16 GB** unified memory |
| **Base model** | `mlx-community/gemma-4-E4B-it-4bit` (local complete snapshot) |
| **Local base path** | `~/models/backups/gemma-4-E4B-it-4bit-pre-dpo-20260711/` |
| **Stack** | Python 3.11 · `mlx-tune` 0.6.0 · `mlx-vlm` 0.6.4 · `mlx-lm` 0.31.3 |
| **Method** | LoRA (rank 8) · **DPO** then **GRPO** · staggered stages for 16GB |
| **Pi model id** | `gemma4-e4b-ft` (provider `local-gemma4-ft`) |

---

## 1. Goal

Further fine-tune a **local Gemma 4 E4B MLX 4-bit** instruct checkpoint for better preference-aligned and format-aware behavior using:

1. **DPO** (Direct Preference Optimization) on preference pairs  
2. **GRPO** (Group Relative Policy Optimization) with a simple math/format reward  

Then serve the result to **Pi** (`~/.pi/agent`) as a single OpenAI-compatible local model for interactive testing, with an eye toward a future **Hugging Face** release after proper eval.

---

## 2. What we produced

### Final adapters (full staggered run)

| Artifact | Path | Size (approx) |
|----------|------|----------------|
| **DPO LoRA** | `~/gemma4-rl-work/gemma4_dpo_adapters/` | ~67 MB `adapters.safetensors` |
| **GRPO LoRA** (served) | `~/gemma4-rl-work/gemma4_grpo_adapters/` | ~67 MB `adapters.safetensors` |
| Stage snapshots | `~/gemma4-rl-work/staggered_stages/{dpo,grpo}_stage{1..4}/` | per-stage copies |
| Pre-full backups | `~/gemma4-rl-work/adapter_backups/` | earlier light-run adapters |

### Adapter config (final)

```json
{
  "fine_tune_type": "lora",
  "num_layers": 42,
  "lora_parameters": {
    "rank": 8,
    "scale": 2.0,
    "dropout": 0.0,
    "keys": [
      "self_attn.q_proj",
      "self_attn.k_proj",
      "self_attn.v_proj",
      "self_attn.o_proj",
      "mlp.gate_proj",
      "mlp.up_proj",
      "mlp.down_proj"
    ]
  }
}
```

### Base model backup

Taken **before** fine-tuning from a **complete** HF cache snapshot (not the incomplete `refs/main` download that was missing `model.safetensors`):

- Path: `~/models/backups/gemma-4-E4B-it-4bit-pre-dpo-20260711/`
- Source snapshot: `deb1db712068b1c9f83fb1c97f08c1204b9459a1`
- Weights: hardlinked/copied from HF blob store (~4.9 GB `model.safetensors`)

**Important:** Latest Hub `main` for this repo was incomplete on this machine; training used the **local complete** weights with `strict=False` for audio-tower layout mismatch vs current `mlx-vlm`.

---

## 3. Training recipe

### 3.1 DPO (full staggered)

| Setting | Value |
|---------|--------|
| Dataset | `Intel/orca_dpo_pairs` (cached offline) |
| Pairs used | **200** (filtered short examples, max ~800 chars prompt+answer) |
| Steps | **200** total |
| Staging | **4 × 50 steps** (save → unload → clear Metal cache → resume weights) |
| Sequence length | 224 (max), prompt cap 144 |
| Batch size | 1 |
| LR | 5e-6 |
| β (DPO) | 0.1 |
| `precompute_ref_logprobs` | **False** (true path hung / thrashed on 16GB) |
| LoRA | r=8, α=16, attn + MLP projections |
| Loss observed | Stayed near **~0.6914** (`ln 2` ≈ random baseline) through stages |

**Script:** `~/gemma4-rl-work/gemma4_staggered_full.py`  
**Log:** `~/gemma4-rl-work/staggered_full.log`  
**Completed:** 2026-07-12 ~04:30 IST (DPO) / ~04:33 IST (all stages)

### 3.2 GRPO (after DPO)

| Setting | Value |
|---------|--------|
| Dataset | Local synthetic math prompts (format + correctness reward) |
| Steps | **20** total |
| Staging | **4 × 5 steps** |
| Generations / prompt | 2 |
| Max completion | 48 tokens |
| Temperature | 0.9 |
| LR | 1e-6 |
| Reward | `<answer>` format + exact match + small length prior |

Warm-start: stage 1 loaded **DPO** adapter weights via trainable `load_weights` path (not `load_adapter()`, which freezes trainables on this stack).

### 3.3 Why staggered mode?

On **16 GB M4**, a single long DPO session hit:

- Metal **OOM** (`kIOGPUCommandBufferCallbackErrorOutOfMemory`)
- Multi-minute stalls on reference log-prob precompute
- Memory thrash with large logits vocab (~262k) on Gemma 4 VLM

Staggered training = same full step/pair budget, but **restart process memory between chunks**.

---

## 4. Engineering workarounds (worth documenting for reproducibility)

| Issue | Workaround |
|-------|------------|
| Gemma 4 is multimodal | Use `mlx_tune.FastVisionModel`, not `FastLanguageModel` |
| Weight layout vs mlx-vlm | `strict=False` on load |
| DPO expects raw logits | Runtime proxy unwraps `LanguageModelOutput.logits` |
| Ref precompute hang | `precompute_ref_logprobs=False` |
| `load_adapter()` freezes LoRA | Resume with `load_weights(..., strict=False)` after `get_peft_model` |
| Unfreezing whole model | Causes `QuantizedMatmul::vjp` — do **not** `unfreeze()` base |
| Pi stream errors | Custom server must emit SSE + final `"finish_reason":"stop"` + `[DONE]` |

### Key scripts

| File | Role |
|------|------|
| `~/gemma4_dpo_train.py` | Standalone DPO (shorter / experimental) |
| `~/gemma4_grpo_train.py` | Standalone GRPO (shorter / experimental) |
| `~/gemma4-rl-work/gemma4_staggered_full.py` | **Full** staggered DPO+GRPO |
| `~/gemma4-rl-work/run_staggered_full.sh` | Launcher |
| `~/gemma4-rl-work/serve_openai_ft.py` | OpenAI-compatible local server for Pi |
| `~/gemma4-rl-work/serve_gemma4_ft.sh` | Server shell wrapper |
| `~/gemma4-rl-work/bench_ft_model.py` | Latency / quality bench |
| `~/Library/LaunchAgents/ai.local.gemma4-ft.plist` | Optional LaunchAgent for server |

---

## 5. Serving to Pi

### Config (`~/.pi/agent/models.json`)

Single model (not separate DPO/GRPO entries):

```json
"local-gemma4-ft": {
  "baseUrl": "http://127.0.0.1:8088/v1",
  "api": "openai-completions",
  "apiKey": "local",
  "models": [
    {
      "id": "gemma4-e4b-ft",
      "name": "Gemma 4 E4B FT (Local DPO→GRPO)"
    }
  ]
}
```

### Server

- Endpoint: `http://127.0.0.1:8088/v1`
- Loads: base backup + **GRPO** adapters (post full pipeline)
- Streaming: OpenAI SSE with `finish_reason: "stop"` and `data: [DONE]` (required by Pi)

```bash
# start
ADAPTER_PATH=~/gemma4-rl-work/gemma4_grpo_adapters \
  python3.11 ~/gemma4-rl-work/serve_openai_ft.py --host 127.0.0.1 --port 8088

# health
curl -s http://127.0.0.1:8088/health
```

---

## 6. Observability metrics

### 6.1 Post–full staggered train (authoritative)

**Re-run date:** 2026-07-12 · adapters = full DPO 200 + GRPO 20  
**Detail report:** [`OBSERVABILITY_METRICS.md`](./OBSERVABILITY_METRICS.md)  
**Raw JSON:** `bench_results.json` · `bench_results_full.json`

| Metric | Value |
|--------|------:|
| Load | **20.55 s** |
| Short complete latency (“Ready”) | **0.29 s** |
| Math `17×19` + `<answer>` | **323** ✅ |
| Max throughput (medium gen) | **21.42 t/s** |
| Mean throughput (3 speed runs) | **12.1 t/s** |
| Debug scripts review | **15.72 t/s** · 700 tok · **44.5 s** |

| Speed prompt | Tokens | Time (s) | t/s | Result |
|--------------|-------:|---------:|----:|--------|
| one word ready | 1 | 0.29 | 3.4 | `Ready` |
| 17×19 format | 9 | 0.79 | 11.5 | `<answer>323</answer>` |
| LoRA 3 bullets | 104 | 4.86 | 21.4 | coherent |

**TTFT note:** non-stream path only (`stream_generate` broken) → times are full completion, not true first-token.

**Debug quality:** Structured OOM / logits-proxy / ref-logprob / cache / batch-size analysis for DPO script; truncated before deep GRPO freeze analysis.

### 6.2 Pre-full light adapters (historical)

Earlier light GRPO bench (same harness): load ~21.3 s · max ~19.3 t/s · mean ~11.2 t/s · debug ~14.5 t/s.  
Full staggered re-bench is **slightly faster**, quality signals similar — see comparison table in `OBSERVABILITY_METRICS.md`.

---

## 7. Known limitations (be honest for HF card)

1. **DPO loss plateau** near 0.6914 — limited evidence of strong preference learning on this run; may need more steps, better data, LR schedule, or ref precompute on larger RAM.  
2. **GRPO reward** is toy math/format — not a general alignment suite.  
3. **Base is 4-bit MLX VLM** with load quirks (`strict=False`); not a clean drop-in for all HF toolchains.  
4. **Adapters only** published path — consumers need matching base + mlx-tune/mlx-vlm stack.  
5. **No formal evals yet** (MMLU, GSM8K, MT-Bench, preference win-rate, regression suite).  
6. **16GB constrained** hyperparams (seq, batch, stage size) — not a “max quality” kitchen-sink run.  
7. Pi entry is **local server**, not automatic Hub download.

---

## 8. Suggested eval before any HF publish

Minimum bar:

- [ ] Re-run latency bench (TTFT with real streaming, t/s, long-context)  
- [ ] Side-by-side: **base vs DPO vs GRPO** on 30–50 preference prompts  
- [ ] GSM8K or local math set (format + accuracy)  
- [ ] Instruction following / refusal sanity  
- [ ] Memory & crash soak (30 min multi-turn on Pi)  
- [ ] Document exact base revision + adapter commit hashes  
- [ ] License check: Gemma terms + Orca DPO dataset license + your adapter license  

Nice-to-have for HF:

- [ ] Merge or provide load script (`from_pretrained` base + `load_adapter`)  
- [ ] GGUF / Ollama path only if conversion quality holds  
- [ ] Model card with intended use, limitations, training data, eval tables  
- [ ] `README` one-liner install for MLX Mac users  

---

## 9. Is it worth publishing to Hugging Face?

### Short answer

**Worth preparing as a niche / experimental release after testing — not worth marketing as a strong general Gemma-4 upgrade yet.**

### Why it *can* be worth publishing

| Pro | Detail |
|-----|--------|
| **Reproducible Apple-Silicon path** | Staggered DPO→GRPO on **16GB M4** is a real, documented constraint people hit |
| **Engineering value** | Workarounds (strict=False, logits unwrap, no freeze-on-load, Pi SSE) help others |
| **Small download** | ~67 MB LoRA vs multi-GB full model |
| **Community interest** | Gemma 4 + MLX + LoRA/DPO/GRPO is timely |
| **Honest experimental card** | “Preference + format LoRA on E4B-it-4bit, trained under 16GB limits” is a clear niche |

### Why *not* publish yet (or publish carefully)

| Con | Detail |
|-----|--------|
| **Weak training signal so far** | DPO loss flat at ~ln2; GRPO rewards noisy / often equal-skip |
| **No public eval numbers** | Without win-rate or task metrics, Hub clutter risk |
| **Stack friction** | VLM + 4-bit + adapter path is not one-click for most HF users |
| **Data is public Orca subset + synthetic math** | Differentiated value is the *recipe and Mac-16GB story*, not proprietary data |
| **Brand risk** | Shipping without eval can look like “LoRA dump” |

### Recommended publish strategy

1. **Now:** Keep local + Pi; finish eval checklist above.  
2. **If evals show *any* clear win** (format adherence, preference win-rate, or lower crash rate on Mac):  
   - Publish **`adapters-only`** repo, e.g. `username/gemma-4-e4b-it-mlx-dpo-grpo-lora`  
   - Strong model card: hardware, hyperparams, staggered recipe, limitations  
   - Tag: `experimental`, `mlx`, `lora`, `apple-silicon`  
3. **If evals are flat:**  
   - Still optional: publish a **training notes / recipe** Space or gist (high educational value)  
   - Or a small “16GB staggered DPO/GRPO playbook” rather than claiming model quality  
4. **Do not** claim SOTA / “best Gemma 4 local” without numbers.

### Opinion (direct)

**Yes — publish after testing, but as an experimental Mac-MLX LoRA + training report, not as a flagship fine-tune.**  
The staggered 200-step DPO + GRPO pipeline on 16GB is the interesting artifact; the adapters are only worth a model repo if you can show they *change behavior in a measurable way* vs base.

---

## 10. Quick commands cheat sheet

```bash
# Full staggered train
~/gemma4-rl-work/run_staggered_full.sh
# log
tail -f ~/gemma4-rl-work/staggered_full.log

# Serve for Pi
python3.11 ~/gemma4-rl-work/serve_openai_ft.py --host 127.0.0.1 --port 8088

# Bench
python3.11 ~/gemma4-rl-work/bench_ft_model.py

# Pi model
# provider: local-gemma4-ft
# model:    gemma4-e4b-ft
```

---

## 11. License & attribution (draft for HF card)

- **Base model:** Google Gemma 4 — follow Gemma license / acceptable use.  
- **Preference data:** Intel Orca DPO pairs — follow dataset license / citation.  
- **GRPO data:** synthetic arithmetic prompts (local).  
- **Code/adapters:** declare your chosen license (e.g. Apache-2.0 for scripts; adapters may need to inherit Gemma terms).

---

## 12. Changelog (session summary)

1. Diagnosed incomplete HF download; trained from local complete base.  
2. Fixed mlx-tune load path for Gemma 4 VLM + DPO logits.  
3. Survived Metal OOM via smaller runs, then **staggered full 200 DPO + 20 GRPO**.  
4. Integrated single model into **Pi** via local OpenAI server + streaming fix.  
5. Ran preliminary latency/debug benches; documented publish guidance.  
6. Completed **staggered full** DPO 200 + GRPO 20; re-ran observability metrics on final GRPO adapters; wrote `OBSERVABILITY_METRICS.md`.

---

*Document generated for local project records and future HF model-card drafting. Re-run evals after any further training before public release.*

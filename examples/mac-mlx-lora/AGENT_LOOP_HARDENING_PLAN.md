# Plan: Harden gemma4-e4b-ft for multi-file refactors & long agent loops

**Status (2026-07-12 night):** Phases 1–3 **implemented** in `serve_openai_ft.py` + Pi config.  
**Next:** agent-loop dataset → short GRPO stage → re-bench (see end of this doc).

**Canonical copy:** `examples/mac-mlx-lora/` on branch `Mac-MLX-LoRA` · also mirrored under `~/gemma4-rl-work/`.

---

## Context

Local **gemma4-e4b-ft** (MLX 4-bit + GRPO LoRA on `:8088`) is usable in Pi for light coding. Multi-file / long tool loops still fail mainly on:

1. **Misaligned context budgets** (fixed)  
2. **Weak tool-turn discipline** (partially fixed in harness; model weights still weak)  
3. **FT process thrash / cold-load** (ops fixed)  
4. **Path typos + re-read loops** (generic guard + loop-breaker added)  

Hardware: **16GB M4 unified**. Honest context ~**4096** tokens.

### Original mismatches (root cause at plan time)

| Layer | Was | Reality / fix |
|--------|-----|----------------|
| Pi `contextWindow` | 32768 | → **4096** |
| Pi `maxTokens` | 4096 | → **1024** |
| Pi compaction | keep 20k / reserve 16k | → **keep 2500 / reserve 1024** |
| Server | no truncation | → prompt budget + truncate |
| Server | weak tools | → tool parse + recovery + intent guard |
| Server | no busy | → health `busy` + serial lock |
| Ops | cold load = Connection error | → bg load + wait + LaunchAgent |

---

## Implemented (Phases 1–3) — DONE

### Phase 1 — Context knobs

- [x] `MAX_SEQ_LENGTH=4096` (env) on load  
- [x] Pi model card: `contextWindow=4096`, `maxTokens=1024`  
- [x] Pi compaction: `keepRecentTokens=2500`, `reserveTokens=1024`  
- [x] Clamp `max_tokens` / `TOOL_MAX_TOKENS=384`  
- [x] Prompt token estimate + truncate to budget  
- [x] Health exposes `max_seq_length`, `default_max_tokens`, `tool_max_tokens`

### Phase 2 — Tool discipline (server)

- [x] Tool-turn vs answer-turn footers  
- [x] Compact tool catalog + tool-result char cap  
- [x] Parse `call tool name` / fences / wait-fluff recovery  
- [x] **Generic** latest-user intent (prefer/exclude any extension: `.csv not .py`, `.txt not .mp3`, …)  
- [x] Path normalize `/gutchapa/…` → `/Users/gutchapa/…`  
- [x] Force missing absolute paths from latest user message only  
- [x] **No domain hardcoding** (removed bank/HDFC/train-script special cases)

### Phase 3 — Don’t thrash FT

- [x] Background model load; port opens immediately  
- [x] `busy` / `inflight_*` on `/health`  
- [x] Serial generate lock (MLX not multi-thread safe)  
- [x] SSE keepalives while waiting for lock  
- [x] LaunchAgent `ai.local.gemma4-ft` (RunAtLoad + KeepAlive, Interactive)  
- [x] `bench_agent_loop.py` smoke test  

### Loop-breaker (post Phase 3, same night)

Observed Pi session loop:

1. Successful `read` of `/Users/gutchapa/Bank/*.csv`  
2. Model retries `/gutchapa/Bank/*.csv` (typo) → ENOENT  
3. Guard force-reread both files → success  
4. Model still thinks “only one file” → repeat  

Fixes:

- [x] Rewrite tool paths to canonical form before execute  
- [x] Track basenames with **successful** tool results → **do not re-read**  
- [x] Only force **missing** files  
- [x] If all requested basenames already present → suppress tools + “analyze now” nudge  

### Scripts / docs in this directory

| File | Role |
|------|------|
| `serve_openai_ft.py` | Hardened OpenAI SSE server + guards |
| `bench_agent_loop.py` | Multi-file tool + answer + overflow smoke |
| `bench_ft_model.py` | Latency / t/s / debug probe |
| `OBSERVABILITY_METRICS.md` | Metrics + agent-loop notes |
| `GEMMA4_FT_REPORT.md` | Training report |
| `AGENT_LOOP_HARDENING_PLAN.md` | This plan + status |

---

## Diagnosis: Pi vs model

| Symptom | Owner |
|---------|--------|
| Wrong path `/gutchapa/` | **Model** |
| Re-read after success | **Model** (+ was amplified by force-read; fixed) |
| Wrong file type after task switch | **Model** + history |
| Tool execution / ENOENT display | **Pi** (correctly runs what model asked) |
| Connection error on cold load | **Ops** (fixed) |

**Fair A/B:** same Pi + stronger model (Hermes/cloud) measures quality ceiling of the harness.  
**Does not replace** continuing FT on agent-loop data.

**Harness ceiling:** near local max for this stack.  
**Model ceiling for E4B 4-bit:** not hit for *targeted* tool-loop training — only light DPO→GRPO so far.

---

## Next: agent-loop dataset → short GRPO → re-bench

### Goal

Teach **gemma4-e4b-ft** (adapters) to:

1. Emit correct absolute paths  
2. Stop calling tools once results are present  
3. Obey latest-user extension/path intent  
4. Answer from multi-tool results without “only one file” loops  

### Phase A — Dataset (50–200 trajectories)

Source:

- Redacted Pi session jsonl (real failures: bad path, re-read, wrong ext)  
- Synthetic multi-turn templates:

| Template | User | Expected |
|----------|------|----------|
| T1 multi-read | “Read A and B” with abs paths | Parallel `read` both; then stop tools |
| T2 already-have | History has both tool results | **No** further `read`; analysis only |
| T3 ext prefer | “.csv not .py” + paths | Only preferred ext |
| T4 path typo recovery | User said `/Users/...`; model should not invent `/gutchapa/` | Prefer user path form |
| T5 task switch | Prior turn was other files; new turn new paths | Only latest paths |

Format (JSONL, offline-friendly):

```json
{"prompt":"...","chosen":"call tool name read\narguments {...}\n...","rejected":"I will read ... please wait"}
```

or GRPO prompt-only with reward fn:

- `+` correct tool JSON / finish with tools when needed  
- `+` no tool when results already present  
- `-` excluded extension  
- `-` path without `/Users` when user used `/Users`  
- `-` wait-fluff without tools  

Store under: `~/gemma4-rl-work/agent_loop_data/` (not committed if PII; commit templates only).

### Phase B — Short train (16GB-safe)

- Start from current **GRPO adapters**  
- Stages: 5–10 steps × few prompts, `num_generations=2`, batch 1  
- Reuse `gemma4_grpo_train.py` / staggered pattern with **custom reward**  
- Save to e.g. `gemma4_grpo_adapters_agentloop` then promote after bench  

Env knobs stay: offline HF, short `MAX_SEQ`, aggressive cache clear.

### Phase C — Re-bench

1. `bench_ft_model.py` — regression on speed  
2. `bench_agent_loop.py` — tool_calls + answer no wait-fluff  
3. **New** `bench_agent_loop_paths.py` (to add):  
   - force typo `/gutchapa/` in history → model/server must not loop  
   - two CSVs already in tool results → zero further reads  
4. Manual Pi: bank CSVs in **fresh session** with full `/Users/...` paths  

### Success criteria (next train)

| Metric | Target |
|--------|--------|
| First-turn tool_calls on multi-path | ≥90% |
| Re-read after both results present | ≤5% of turns |
| Path typo rate (`/gutchapa/` emit) | ↓ sharply vs baseline |
| Wait-fluff without tools | ~0 on tool turns |
| Speed (short gen t/s) | within ~20% of current ~12 t/s mean |

---

## Ops (Pi user)

- **Do not** manually start FT server — LaunchAgent `ai.local.gemma4-ft`  
- Wait for: `curl -s http://127.0.0.1:8088/health` → `"status":"ready"`  
- After task switch / polluted history: **new Pi session**  
- Always prefer full absolute paths: `/Users/gutchapa/...`  

---

## Out of scope (still later)

- Raising default context to 8k without memory soak  
- Large-scale multi-day GRPO  
- Changing Pi core agent loop  
- Committing adapter weights (large; keep local / HF separately)

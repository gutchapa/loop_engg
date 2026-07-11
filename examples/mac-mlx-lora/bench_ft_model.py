#!/usr/bin/env python3
"""Benchmark fine-tuned Gemma4: TTFT, tokens/s, and code-debug quality on DPO/GRPO scripts."""

from __future__ import annotations

import json
import os
import statistics
import time
from pathlib import Path

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

MODEL = "/Users/gutchapa/models/backups/gemma-4-E4B-it-4bit-pre-dpo-20260711"
ADAPTER = "/Users/gutchapa/gemma4-rl-work/gemma4_grpo_adapters"
DPO_SCRIPT = Path("/Users/gutchapa/gemma4_dpo_train.py")
GRPO_SCRIPT = Path("/Users/gutchapa/gemma4_grpo_train.py")
OUT = Path("/Users/gutchapa/gemma4-rl-work/bench_results.json")


def count_tokens(tokenizer, text: str) -> int:
    try:
        ids = tokenizer.encode(text)
        return len(ids)
    except Exception:
        return max(1, len(text.split()))


def load_model():
    import mlx.core as mx
    from mlx_tune import FastVisionModel

    try:
        mx.set_cache_limit(64 * 1024 * 1024)
    except Exception:
        pass

    print("Loading model + adapters...", flush=True)
    t0 = time.perf_counter()
    wrapper, processor = FastVisionModel.from_pretrained(
        MODEL, max_seq_length=4096, load_in_4bit=True, strict=False
    )
    wrapper = FastVisionModel.get_peft_model(
        wrapper,
        r=8,
        lora_alpha=16,
        target_modules=[
            "q_proj", "k_proj", "v_proj", "o_proj",
            "gate_proj", "up_proj", "down_proj",
        ],
    )
    wrapper.load_adapter(ADAPTER)
    load_s = time.perf_counter() - t0
    print(f"Load time: {load_s:.1f}s", flush=True)
    tok = getattr(processor, "tokenizer", processor)
    return wrapper, processor, tok, load_s


def make_prompt(processor, user: str) -> str:
    msgs = [{"role": "user", "content": user}]
    try:
        if hasattr(processor, "apply_chat_template"):
            return processor.apply_chat_template(
                msgs, tokenize=False, add_generation_prompt=True
            )
    except Exception:
        pass
    return f"USER: {user}\nASSISTANT:"


def generate_timed(wrapper, processor, tok, prompt: str, max_tokens: int, temperature: float = 0.2):
    """Return text, ttft_s, total_s, n_tokens."""
    if hasattr(wrapper, "stream_generate"):
        t0 = time.perf_counter()
        ttft = None
        pieces = []
        try:
            for chunk in wrapper.stream_generate(
                prompt=prompt, max_tokens=max_tokens, temperature=temperature
            ):
                if ttft is None:
                    ttft = time.perf_counter() - t0
                if isinstance(chunk, str):
                    pieces.append(chunk)
                else:
                    pieces.append(
                        getattr(chunk, "text", None)
                        or getattr(chunk, "token", None)
                        or str(chunk)
                    )
            total = time.perf_counter() - t0
            # Prefer last piece if cumulative stream
            if pieces and len(pieces[-1]) >= max(len(p) for p in pieces):
                text = pieces[-1]
            else:
                text = "".join(pieces)
            n = count_tokens(tok, text)
            return text, (ttft if ttft is not None else total), total, n
        except Exception as e:
            print(f"stream_generate failed ({e}); fallback generate", flush=True)

    t0 = time.perf_counter()
    text = wrapper.generate(
        prompt=prompt, max_tokens=max_tokens, temperature=temperature, verbose=False
    )
    total = time.perf_counter() - t0
    if not isinstance(text, str):
        text = str(text)
    n = count_tokens(tok, text)
    # no streaming → TTFT is upper-bounded by total (mark same)
    return text, total, total, n


def clear_cache():
    try:
        import mlx.core as mx

        mx.clear_cache()
    except Exception:
        pass


def bench_speed(wrapper, processor, tok):
    prompts = [
        ("Reply with exactly one word: ready", 16),
        ("What is 17*19? Put only the number in <answer></answer> tags.", 64),
        ("Explain in 3 short bullet points what LoRA fine-tuning is.", 128),
    ]
    # warmup
    p = make_prompt(processor, prompts[0][0])
    _ = wrapper.generate(prompt=p, max_tokens=8, temperature=0.0, verbose=False)
    clear_cache()

    results = []
    for user, max_tok in prompts:
        prompt = make_prompt(processor, user)
        text, ttft, total, n = generate_timed(
            wrapper, processor, tok, prompt, max_tok, temperature=0.2
        )
        tps = (n / total) if total > 0 else 0.0
        rec = {
            "prompt": user,
            "max_tokens": max_tok,
            "ttft_s": round(ttft, 3),
            "total_s": round(total, 3),
            "completion_tokens_est": n,
            "tokens_per_sec": round(tps, 2),
            "output_preview": text[:400].replace("\n", "\\n"),
            "ttft_is_approx": ttft == total,
        }
        results.append(rec)
        print(json.dumps(rec, indent=2), flush=True)
        clear_cache()
    return results


def bench_debug(wrapper, processor, tok):
    dpo = DPO_SCRIPT.read_text()[:5500]
    grpo = GRPO_SCRIPT.read_text()[:5500]
    user = f"""You are a senior Python debugging engineer on Apple Silicon MLX.

Review these two training scripts (DPO then GRPO for Gemma 4).

For EACH script report:
1) Critical bugs / crash risks (Metal OOM, wrong APIs, frozen adapters, logits shape)
2) 16GB M4 performance risks
3) Concrete fixes with config/function names

=== gemma4_dpo_train.py ===
```python
{dpo}
```

=== gemma4_grpo_train.py ===
```python
{grpo}
```

Be specific and technical."""

    prompt = make_prompt(processor, user)
    print("\n=== DEBUG BENCH ===", flush=True)
    text, ttft, total, n = generate_timed(
        wrapper, processor, tok, prompt, max_tokens=700, temperature=0.25
    )
    tps = n / total if total > 0 else 0.0
    metrics = {
        "ttft_s": round(ttft, 3),
        "total_s": round(total, 3),
        "completion_tokens_est": n,
        "tokens_per_sec": round(tps, 2),
        "ttft_is_approx": ttft == total,
        "output": text,
    }
    print(
        f"TTFT={metrics['ttft_s']}s total={metrics['total_s']}s "
        f"tokens≈{n} t/s={metrics['tokens_per_sec']}",
        flush=True,
    )
    print("--- model output ---", flush=True)
    print(text, flush=True)
    return metrics


def main():
    wrapper, processor, tok, load_s = load_model()
    speed = bench_speed(wrapper, processor, tok)
    debug = bench_debug(wrapper, processor, tok)

    ttfts = [r["ttft_s"] for r in speed]
    tps_list = [r["tokens_per_sec"] for r in speed if r["completion_tokens_est"] > 0]
    summary = {
        "model": MODEL,
        "adapter": ADAPTER,
        "load_time_s": round(load_s, 2),
        "ttft_s_mean": round(statistics.mean(ttfts), 3) if ttfts else None,
        "ttft_s_min": round(min(ttfts), 3) if ttfts else None,
        "tokens_per_sec_mean": round(statistics.mean(tps_list), 2) if tps_list else None,
        "tokens_per_sec_max": round(max(tps_list), 2) if tps_list else None,
        "speed_runs": speed,
        "debug_bench": debug,
        "note": "If stream_generate unavailable, TTFT equals full generation time (upper bound).",
    }
    OUT.write_text(json.dumps(summary, indent=2))
    print("\n=== SUMMARY ===", flush=True)
    slim = {k: summary[k] for k in summary if k not in ("speed_runs", "debug_bench")}
    print(json.dumps(slim, indent=2), flush=True)
    print(f"Full results → {OUT}", flush=True)


if __name__ == "__main__":
    main()

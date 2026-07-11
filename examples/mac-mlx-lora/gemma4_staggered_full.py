#!/usr/bin/env python3
"""
Full DPO (200 pairs / 200 steps) + GRPO in STAGGERED stages for 16GB M4.

Each stage:
  - load base + LoRA
  - optionally load prior adapter weights (keeping them trainable)
  - train a chunk of steps
  - save adapters, unload, clear Metal cache, GC
  - next stage resumes from last adapters

DPO: 4 stages × 50 steps = 200 steps, 200 preference pairs
GRPO: 4 stages × 5 steps = 20 steps (after DPO)
"""

from __future__ import annotations

import gc
import json
import os
import re
import sys
import time
import traceback
from pathlib import Path

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("HF_DATASETS_OFFLINE", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

MODEL_NAME = "/Users/gutchapa/models/backups/gemma-4-E4B-it-4bit-pre-dpo-20260711"
WORK = Path.home() / "gemma4-rl-work"
DPO_ADAPTERS = WORK / "gemma4_dpo_adapters"
GRPO_ADAPTERS = WORK / "gemma4_grpo_adapters"
STAGE_DIR = WORK / "staggered_stages"
LOG = WORK / "staggered_full.log"

# ---- Full targets (staggered) ----
DPO_TOTAL_PAIRS = 200
DPO_TOTAL_STEPS = 200
DPO_STAGE_STEPS = 50  # 4 stages
DPO_MAX_SEQ = 224
DPO_MAX_PROMPT = 144
DPO_MAX_CHARS = 800

GRPO_TOTAL_STEPS = 20
GRPO_STAGE_STEPS = 5  # 4 stages
GRPO_MAX_SEQ = 192


def log(msg: str):
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG, "a") as f:
        f.write(line + "\n")


def install_gemma4_logits_patch():
    import mlx_tune.losses as losses
    import mlx_tune.rl_trainers as rt

    if getattr(losses, "_gemma4_logits_patch", False):
        return

    def make_proxy(model):
        class _Proxy:
            __slots__ = ("_m",)

            def __init__(self, m):
                object.__setattr__(self, "_m", m)

            def __call__(self, *a, **k):
                out = self._m(*a, **k)
                return out.logits if hasattr(out, "logits") else out

            def __getattr__(self, name):
                return getattr(self._m, name)

        return _Proxy(model)

    def patch_first_model_arg(fn):
        def wrapped(*args, **kwargs):
            args = list(args)
            if args:
                args[0] = make_proxy(args[0])
            elif "model" in kwargs:
                kwargs["model"] = make_proxy(kwargs["model"])
            return fn(*args, **kwargs)

        return wrapped

    for name in (
        "compute_log_probs",
        "compute_log_probs_with_lengths",
        "compute_log_probs_pair_shared_prefix",
        "generate_with_log_probs",
        "dpo_loss",
        "grpo_loss",
        "grpo_batch_loss",
        "compute_reference_logprobs",
    ):
        if hasattr(losses, name):
            setattr(losses, name, patch_first_model_arg(getattr(losses, name)))

    rt.compute_log_probs_with_lengths = losses.compute_log_probs_with_lengths
    rt.compute_dpo_loss = losses.dpo_loss
    rt.grpo_batch_loss = losses.grpo_batch_loss
    rt.generate_with_log_probs = losses.generate_with_log_probs
    rt.compute_reference_logprobs = losses.compute_reference_logprobs
    losses._gemma4_logits_patch = True
    log("Installed Gemma4 logits unwrap patch")


def mlx_cleanup():
    import mlx.core as mx

    gc.collect()
    try:
        mx.clear_cache()
    except Exception:
        pass
    gc.collect()


def setup_mlx_memory():
    import mlx.core as mx

    try:
        mx.set_cache_limit(64 * 1024 * 1024)
    except Exception:
        pass
    try:
        mx.set_memory_limit(12 * 1024 * 1024 * 1024)
    except Exception:
        pass


def load_peft_model(max_seq: int, r: int = 8):
    from mlx_tune import FastVisionModel

    model, processor = FastVisionModel.from_pretrained(
        MODEL_NAME,
        max_seq_length=max_seq,
        load_in_4bit=True,
        strict=False,
    )
    model = FastVisionModel.get_peft_model(
        model,
        r=r,
        lora_alpha=16,
        target_modules=[
            "q_proj", "k_proj", "v_proj", "o_proj",
            "gate_proj", "up_proj", "down_proj",
        ],
    )
    return model, processor


def load_adapter_weights_trainable(model, adapter_dir: Path) -> int:
    """Load adapter safetensors without load_adapter() freeze path."""
    import mlx.core as mx
    from mlx.utils import tree_flatten

    weights_path = adapter_dir / "adapters.safetensors"
    if not weights_path.exists():
        log(f"No prior adapters at {weights_path}")
        return 0

    weights = mx.load(str(weights_path))
    # load into underlying module
    target = model.model if hasattr(model, "model") else model
    try:
        target.load_weights(list(weights.items()), strict=False)
    except Exception as e:
        log(f"load_weights warning: {e}; trying flat apply")
        # best-effort: ignore missing
        try:
            target.load_weights(list(weights.items()), strict=False)
        except Exception as e2:
            log(f"adapter load failed: {e2}")
            return 0

    if hasattr(model, "train"):
        model.train()
    if hasattr(target, "train"):
        target.train()

    n = len(tree_flatten(target.trainable_parameters()))
    log(f"Loaded adapters from {adapter_dir} | trainable tensors={n}")
    return n


def save_adapters(model, dest: Path, stage_tag: str):
    dest.mkdir(parents=True, exist_ok=True)
    model.save_pretrained(str(dest))
    # also stage snapshot
    snap = STAGE_DIR / stage_tag
    snap.mkdir(parents=True, exist_ok=True)
    model.save_pretrained(str(snap))
    log(f"Saved adapters → {dest} and stage {snap}")


def wrap_train_clear_cache(trainer):
    import mlx.core as mx

    orig = trainer._train_native

    def _train():
        import builtins

        real = print

        def hooked(*a, **k):
            real(*a, **k)
            msg = " ".join(str(x) for x in a)
            if "Step " in msg:
                try:
                    mx.clear_cache()
                except Exception:
                    pass
                gc.collect()

        builtins.print = hooked
        try:
            return orig()
        finally:
            builtins.print = real
            mlx_cleanup()

    trainer._train_native = _train


def build_dpo_dataset(n_pairs: int):
    from datasets import load_dataset

    # pull enough then filter short
    raw = load_dataset("Intel/orca_dpo_pairs", split="train[:800]")

    def to_prompt(ex):
        sys = (ex.get("system") or "").strip()
        q = (ex.get("question") or "").strip()
        prompt = f"{sys}\n\n{q}".strip() if sys else q
        return {
            "prompt": prompt[:DPO_MAX_CHARS],
            "chosen": (ex.get("chosen") or "")[:500],
            "rejected": (ex.get("rejected") or "")[:500],
        }

    ds = raw.map(to_prompt)
    ds = ds.filter(
        lambda x: len(x["prompt"]) + len(x["chosen"]) < DPO_MAX_CHARS
        and len(x["prompt"]) + len(x["rejected"]) < DPO_MAX_CHARS
        and len(x["chosen"]) > 8
        and len(x["rejected"]) > 8
    )
    drop = [c for c in ds.column_names if c not in ("prompt", "chosen", "rejected")]
    if drop:
        ds = ds.remove_columns(drop)
    n = min(n_pairs, len(ds))
    ds = ds.select(range(n))
    log(f"DPO dataset ready: {len(ds)} pairs (requested {n_pairs})")
    return ds


def run_dpo_stage(stage_idx: int, steps: int, dataset, resume_from: Path | None):
    from mlx_tune import DPOTrainer, DPOConfig
    from mlx.utils import tree_flatten

    log(f"===== DPO STAGE {stage_idx} start | steps={steps} =====")
    model, processor = load_peft_model(DPO_MAX_SEQ, r=8)
    tok = getattr(processor, "tokenizer", processor)

    if resume_from and (resume_from / "adapters.safetensors").exists():
        n = load_adapter_weights_trainable(model, resume_from)
        if n == 0:
            log("WARNING: 0 trainable after resume — continuing with fresh LoRA init on top of base")

    n_train = len(tree_flatten(model.model.trainable_parameters()))
    log(f"Trainable tensors before DPO stage: {n_train}")
    if n_train == 0:
        raise RuntimeError("No trainable params for DPO stage")

    out = WORK / f"gemma4_dpo_out_stage{stage_idx}"
    trainer = DPOTrainer(
        model=model,
        tokenizer=tok,
        train_dataset=dataset,
        args=DPOConfig(
            output_dir=str(out),
            per_device_train_batch_size=1,
            learning_rate=5e-6,
            beta=0.1,
            max_steps=steps,
            max_seq_length=DPO_MAX_SEQ,
            max_prompt_length=DPO_MAX_PROMPT,
            gradient_checkpointing=True,
            logging_steps=5,
            save_steps=max(steps, 1),
            precompute_ref_logprobs=False,
        ),
    )
    wrap_train_clear_cache(trainer)
    trainer.train()
    save_adapters(model, DPO_ADAPTERS, f"dpo_stage{stage_idx}")
    # free
    del trainer, model, processor, tok
    mlx_cleanup()
    log(f"===== DPO STAGE {stage_idx} done =====")


def run_grpo_stage(stage_idx: int, steps: int, dataset, resume_from: Path | None):
    from mlx_tune import GRPOTrainer, GRPOConfig
    from mlx.utils import tree_flatten

    log(f"===== GRPO STAGE {stage_idx} start | steps={steps} =====")
    model, processor = load_peft_model(GRPO_MAX_SEQ, r=8)
    tok = getattr(processor, "tokenizer", processor)

    # Prefer GRPO resume; else warm-start weights from DPO (trainable path)
    if resume_from and (resume_from / "adapters.safetensors").exists():
        load_adapter_weights_trainable(model, resume_from)
    elif (DPO_ADAPTERS / "adapters.safetensors").exists() and stage_idx == 1:
        load_adapter_weights_trainable(model, DPO_ADAPTERS)

    n_train = len(tree_flatten(model.model.trainable_parameters()))
    log(f"Trainable tensors before GRPO stage: {n_train}")
    if n_train == 0:
        raise RuntimeError("No trainable params for GRPO stage")

    def reward_fn(completion: str, answer: str) -> float:
        score = 0.0
        if re.search(r"<answer>.*?</answer>", completion, re.DOTALL):
            score += 1.0
        m = re.search(r"<answer>(.*?)</answer>", completion, re.DOTALL)
        if m and m.group(1).strip() == str(answer).strip():
            score += 2.0
        score += min(len(completion.split()), 30) * 0.01
        return float(score)

    out = WORK / f"gemma4_grpo_out_stage{stage_idx}"
    trainer = GRPOTrainer(
        model=model,
        tokenizer=tok,
        train_dataset=dataset,
        reward_fn=reward_fn,
        args=GRPOConfig(
            output_dir=str(out),
            num_generations=2,
            max_completion_length=48,
            temperature=0.9,
            learning_rate=1e-6,
            max_steps=steps,
            gradient_checkpointing=True,
            logging_steps=1,
            save_steps=max(steps, 1),
        ),
    )
    wrap_train_clear_cache(trainer)
    trainer.train()
    save_adapters(model, GRPO_ADAPTERS, f"grpo_stage{stage_idx}")
    del trainer, model, processor, tok
    mlx_cleanup()
    log(f"===== GRPO STAGE {stage_idx} done =====")


def build_grpo_dataset(n: int = 60):
    from datasets import Dataset

    rows = []
    for a in range(2, 25):
        for b in range(2, 15):
            rows.append(
                {
                    "prompt": f"What is {a}*{b}? Reply with <answer>N</answer> only.",
                    "answer": str(a * b),
                }
            )
    return Dataset.from_list(rows[:n])


def main():
    WORK.mkdir(parents=True, exist_ok=True)
    STAGE_DIR.mkdir(parents=True, exist_ok=True)
    log("=" * 70)
    log("STAGGERED FULL TRAIN START")
    log(
        f"DPO: {DPO_TOTAL_PAIRS} pairs, {DPO_TOTAL_STEPS} steps "
        f"in stages of {DPO_STAGE_STEPS}"
    )
    log(
        f"GRPO: {GRPO_TOTAL_STEPS} steps in stages of {GRPO_STAGE_STEPS}"
    )
    log("=" * 70)

    install_gemma4_logits_patch()
    setup_mlx_memory()

    # ---- DPO stages ----
    dpo_ds = build_dpo_dataset(DPO_TOTAL_PAIRS)
    n_stages = (DPO_TOTAL_STEPS + DPO_STAGE_STEPS - 1) // DPO_STAGE_STEPS
    resume = DPO_ADAPTERS if (DPO_ADAPTERS / "adapters.safetensors").exists() else None
    # If user wants pure full from scratch, ignore old light adapters:
    # always start stage1 from scratch, stages 2+ resume
    for s in range(1, n_stages + 1):
        steps = min(DPO_STAGE_STEPS, DPO_TOTAL_STEPS - (s - 1) * DPO_STAGE_STEPS)
        prev = DPO_ADAPTERS if s > 1 else None
        try:
            run_dpo_stage(s, steps, dpo_ds, resume_from=prev)
        except Exception:
            log(f"DPO STAGE {s} FAILED:\n{traceback.format_exc()}")
            sys.exit(2)
        # pause between stages for memory settle
        time.sleep(3)
        mlx_cleanup()

    log("===== ALL DPO STAGES COMPLETE =====")

    # ---- GRPO stages ----
    grpo_ds = build_grpo_dataset(80)
    g_stages = (GRPO_TOTAL_STEPS + GRPO_STAGE_STEPS - 1) // GRPO_STAGE_STEPS
    for s in range(1, g_stages + 1):
        steps = min(GRPO_STAGE_STEPS, GRPO_TOTAL_STEPS - (s - 1) * GRPO_STAGE_STEPS)
        prev = GRPO_ADAPTERS if s > 1 else None
        try:
            run_grpo_stage(s, steps, grpo_ds, resume_from=prev)
        except Exception:
            log(f"GRPO STAGE {s} FAILED:\n{traceback.format_exc()}")
            # DPO still saved — exit non-zero but keep DPO
            sys.exit(3)
        time.sleep(3)
        mlx_cleanup()

    log("===== ALL STAGES COMPLETE (DPO+GRPO) =====")
    log(f"Final DPO adapters: {DPO_ADAPTERS}")
    log(f"Final GRPO adapters: {GRPO_ADAPTERS}")


if __name__ == "__main__":
    main()

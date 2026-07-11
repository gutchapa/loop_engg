"""
Fuller DPO on local Gemma 4 MLX — tuned for 16GB M4 after freeing Ollama/etc.

Still skips Metal OOM traps:
- short filtered pairs, seq 256, no ref precompute, cache clear per step
"""

import os
import gc

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("HF_DATASETS_OFFLINE", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")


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
    print("Installed Gemma4 logits unwrap patch")


def setup_mlx_memory():
    import mlx.core as mx

    try:
        mx.set_cache_limit(64 * 1024 * 1024)
        print("MLX cache limit: 64MB")
    except Exception as e:
        print("cache limit skip", e)
    try:
        mx.set_memory_limit(12 * 1024 * 1024 * 1024)
        print("MLX memory limit: 12GB")
    except Exception as e:
        print("memory limit skip", e)


install_gemma4_logits_patch()
setup_mlx_memory()

from mlx_tune import FastVisionModel, DPOTrainer, DPOConfig
from datasets import load_dataset
import mlx.core as mx

MODEL_NAME = "/Users/gutchapa/models/backups/gemma-4-E4B-it-4bit-pre-dpo-20260711"
OUT_DIR = os.path.expanduser("~/gemma4-rl-work/gemma4_dpo_out")
ADAPTER_DIR = os.path.expanduser("~/gemma4-rl-work/gemma4_dpo_adapters")

MAX_SEQ = 256
MAX_PROMPT = 160
MAX_CHARS = 900
N_PAIRS = 60
MAX_STEPS = 80

print(f"Loading local model: {MODEL_NAME}")
model, processor = FastVisionModel.from_pretrained(
    model_name=MODEL_NAME,
    max_seq_length=MAX_SEQ,
    load_in_4bit=True,
    strict=False,
)
tokenizer = getattr(processor, "tokenizer", processor)

model = FastVisionModel.get_peft_model(
    model,
    r=8,
    lora_alpha=16,
    target_modules=[
        "q_proj", "k_proj", "v_proj", "o_proj",
        "gate_proj", "up_proj", "down_proj",
    ],
)

dataset = load_dataset("Intel/orca_dpo_pairs", split="train[:400]")


def _orca_to_prompt(ex):
    sys = (ex.get("system") or "").strip()
    q = (ex.get("question") or "").strip()
    prompt = f"{sys}\n\n{q}".strip() if sys else q
    chosen = (ex.get("chosen") or "")[:500]
    rejected = (ex.get("rejected") or "")[:500]
    prompt = prompt[:MAX_CHARS]
    return {"prompt": prompt, "chosen": chosen, "rejected": rejected}


dataset = dataset.map(_orca_to_prompt)
dataset = dataset.filter(
    lambda x: len(x["prompt"]) + len(x["chosen"]) < MAX_CHARS
    and len(x["prompt"]) + len(x["rejected"]) < MAX_CHARS
    and len(x["chosen"]) > 8
    and len(x["rejected"]) > 8
)
n = min(N_PAIRS, len(dataset))
dataset = dataset.select(range(n))
print(f"Using {len(dataset)} preference pairs (seq={MAX_SEQ}, steps={MAX_STEPS})")

drop = [c for c in dataset.column_names if c not in ("prompt", "chosen", "rejected")]
if drop:
    dataset = dataset.remove_columns(drop)

trainer = DPOTrainer(
    model=model,
    tokenizer=tokenizer,
    train_dataset=dataset,
    args=DPOConfig(
        output_dir=OUT_DIR,
        per_device_train_batch_size=1,
        learning_rate=5e-6,
        beta=0.1,
        max_steps=MAX_STEPS,
        max_seq_length=MAX_SEQ,
        max_prompt_length=MAX_PROMPT,
        gradient_checkpointing=True,
        logging_steps=5,
        save_steps=20,
        precompute_ref_logprobs=False,
    ),
)
print(f"DPO: steps={trainer.max_steps} precompute={trainer.precompute_ref_logprobs}")

_orig = trainer._train_native


def _train_gc():
    import builtins

    real = print

    def hooked(*a, **k):
        real(*a, **k)
        msg = " ".join(str(x) for x in a)
        if "Step " in msg and "Loss" in msg:
            try:
                mx.clear_cache()
            except Exception:
                pass
            gc.collect()

    builtins.print = hooked
    try:
        return _orig()
    finally:
        builtins.print = real
        try:
            mx.clear_cache()
        except Exception:
            pass
        gc.collect()


trainer._train_native = _train_gc
trainer.train()

os.makedirs(ADAPTER_DIR, exist_ok=True)
model.save_pretrained(ADAPTER_DIR)
print(f"DPO adapters saved → {ADAPTER_DIR}")

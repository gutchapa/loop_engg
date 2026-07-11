"""
Fuller GRPO on local Gemma 4 MLX after DPO — 16GB-safe.
Does not load DPO adapters (load_adapter freezes trainables).
"""

import os
import re
import json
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
    except Exception:
        pass
    try:
        mx.set_memory_limit(12 * 1024 * 1024 * 1024)
    except Exception:
        pass


install_gemma4_logits_patch()
setup_mlx_memory()

from mlx_tune import FastVisionModel, GRPOTrainer, GRPOConfig
from datasets import Dataset
import mlx.core as mx
from mlx.utils import tree_flatten

MODEL_NAME = "/Users/gutchapa/models/backups/gemma-4-E4B-it-4bit-pre-dpo-20260711"
OUT_DIR = os.path.expanduser("~/gemma4-rl-work/gemma4_grpo_out")
ADAPTER_DIR = os.path.expanduser("~/gemma4-rl-work/gemma4_grpo_adapters")
LOCAL_DATA = os.path.expanduser("~/gemma4-rl-work/grpo_local_math.jsonl")

print(f"Loading local model: {MODEL_NAME}")
model, processor = FastVisionModel.from_pretrained(
    model_name=MODEL_NAME,
    max_seq_length=256,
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

if hasattr(model, "train"):
    model.train()
if hasattr(model, "model") and hasattr(model.model, "train"):
    model.model.train()

n_train = len(tree_flatten(model.model.trainable_parameters()))
print(f"Trainable parameter tensors: {n_train}")
if n_train == 0:
    raise RuntimeError("No trainable LoRA params")


def reward_fn(completion: str, answer: str) -> float:
    score = 0.0
    if re.search(r"<answer>.*?</answer>", completion, re.DOTALL):
        score += 1.0
    m = re.search(r"<answer>(.*?)</answer>", completion, re.DOTALL)
    if m and m.group(1).strip() == str(answer).strip():
        score += 2.0
    score += min(len(completion.split()), 30) * 0.01
    return float(score)


rows = []
for a in range(2, 20):
    for b in range(2, 12):
        rows.append({
            "prompt": f"What is {a}*{b}? Reply with <answer>N</answer> only.",
            "answer": str(a * b),
        })
os.makedirs(os.path.dirname(LOCAL_DATA), exist_ok=True)
with open(LOCAL_DATA, "w") as f:
    for r in rows[:80]:
        f.write(json.dumps(r) + "\n")

dataset = Dataset.from_list(rows[:40])

trainer = GRPOTrainer(
    model=model,
    tokenizer=tokenizer,
    train_dataset=dataset,
    reward_fn=reward_fn,
    args=GRPOConfig(
        output_dir=OUT_DIR,
        num_generations=2,
        max_completion_length=48,
        temperature=0.9,
        learning_rate=1e-6,
        max_steps=20,
        gradient_checkpointing=True,
        logging_steps=1,
        save_steps=5,
    ),
)

_orig = trainer._train_native


def _train_gc():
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
        return _orig()
    finally:
        builtins.print = real
        try:
            mx.clear_cache()
        except Exception:
            pass


trainer._train_native = _train_gc
trainer.train()

os.makedirs(ADAPTER_DIR, exist_ok=True)
model.save_pretrained(ADAPTER_DIR)
print(f"GRPO adapters saved → {ADAPTER_DIR}")

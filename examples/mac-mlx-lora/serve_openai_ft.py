#!/usr/bin/env python3
"""
OpenAI-compatible server for fine-tuned Gemma 4 MLX + LoRA (mlx-tune).

Pi provider: local-gemma4-ft → http://127.0.0.1:8088/v1
Single model: gemma4-e4b-ft

Pi requires streaming SSE with finish_reason (non-null) or it errors:
  "Stream ended without finish_reason"
"""

from __future__ import annotations

import argparse
import json
import os
import time
import uuid
from typing import Any, Generator, List, Optional

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
import uvicorn

MODEL_PATH = os.environ.get(
    "MODEL_PATH",
    "/Users/gutchapa/models/backups/gemma-4-E4B-it-4bit-pre-dpo-20260711",
)
ADAPTER_PATH = os.environ.get(
    "ADAPTER_PATH",
    "/Users/gutchapa/gemma4-rl-work/gemma4_grpo_adapters",
)
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8088"))
DEFAULT_MAX_TOKENS = int(os.environ.get("MAX_TOKENS", "1024"))

app = FastAPI(title="Gemma4-FT Local Server")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

_wrapper = None
_processor = None
_model_id = "gemma4-e4b-ft"


def load_ft_model():
    global _wrapper, _processor
    import mlx.core as mx
    from mlx_tune import FastVisionModel

    try:
        mx.set_cache_limit(64 * 1024 * 1024)
    except Exception:
        pass

    print(f"Loading VLM={MODEL_PATH}", flush=True)
    _wrapper, _processor = FastVisionModel.from_pretrained(
        MODEL_PATH,
        max_seq_length=4096,
        load_in_4bit=True,
        strict=False,
    )
    _wrapper = FastVisionModel.get_peft_model(
        _wrapper,
        r=8,
        lora_alpha=16,
        target_modules=[
            "q_proj", "k_proj", "v_proj", "o_proj",
            "gate_proj", "up_proj", "down_proj",
        ],
    )
    if ADAPTER_PATH and os.path.isdir(ADAPTER_PATH):
        print(f"Loading adapters={ADAPTER_PATH}", flush=True)
        _wrapper.load_adapter(ADAPTER_PATH)
    if hasattr(_wrapper, "eval"):
        try:
            _wrapper.eval()
        except Exception:
            pass
    print("Model ready.", flush=True)


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="allow")
    role: str
    content: Any = None


class ChatCompletionRequest(BaseModel):
    """Accept Pi/OpenAI extras (tools, stream_options, etc.) without 422."""
    model_config = ConfigDict(extra="allow")

    model: Optional[str] = None
    messages: List[ChatMessage] = Field(default_factory=list)
    max_tokens: Optional[int] = None
    temperature: Optional[float] = 0.7
    top_p: Optional[float] = 1.0
    stream: Optional[bool] = False
    stop: Optional[Any] = None


def _content_to_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, str):
                parts.append(p)
            elif isinstance(p, dict):
                if p.get("type") == "text":
                    parts.append(p.get("text") or "")
                elif "text" in p:
                    parts.append(str(p["text"]))
        return "\n".join(parts)
    return str(content)


def messages_to_prompt(messages: List[ChatMessage]) -> str:
    chat = []
    system_bits = []
    for m in messages:
        text = _content_to_text(m.content).strip()
        if not text:
            continue
        role = m.role
        if role == "system":
            system_bits.append(text)
            continue
        if role not in ("user", "assistant"):
            role = "user"
        chat.append({"role": role, "content": text})

    if system_bits:
        if chat and chat[0]["role"] == "user":
            chat[0]["content"] = "\n\n".join(system_bits) + "\n\n" + chat[0]["content"]
        else:
            chat.insert(0, {"role": "user", "content": "\n\n".join(system_bits)})

    if not chat:
        chat = [{"role": "user", "content": "Hello"}]

    try:
        if _processor is not None and hasattr(_processor, "apply_chat_template"):
            return _processor.apply_chat_template(
                chat, tokenize=False, add_generation_prompt=True
            )
    except Exception as e:
        print(f"chat_template failed: {e}", flush=True)

    lines = []
    for m in chat:
        lines.append(f"{m['role'].upper()}: {m['content']}")
    lines.append("ASSISTANT:")
    return "\n".join(lines)


def run_generate(prompt: str, max_tokens: int, temperature: float) -> str:
    text = _wrapper.generate(
        prompt=prompt,
        max_tokens=max_tokens,
        temperature=temperature,
        verbose=False,
    )
    if not isinstance(text, str):
        text = str(text)
    return text


def sse_chunk(cid: str, model: str, created: int, delta: dict, finish_reason: Optional[str]) -> str:
    payload = {
        "id": cid,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "delta": delta,
                "finish_reason": finish_reason,
            }
        ],
    }
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def stream_completion(req: ChatCompletionRequest) -> Generator[str, None, None]:
    """OpenAI SSE stream ending with finish_reason=stop and [DONE]."""
    prompt = messages_to_prompt(req.messages)
    max_tokens = req.max_tokens or DEFAULT_MAX_TOKENS
    temp = 0.0 if req.temperature is None else float(req.temperature)
    model = req.model or _model_id
    cid = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    created = int(time.time())

    # Role header chunk (OpenAI-compatible)
    yield sse_chunk(cid, model, created, {"role": "assistant", "content": ""}, None)

    try:
        text = run_generate(prompt, max_tokens, temp)
    except Exception as e:
        # Surface error then still close stream with finish_reason so clients don't hang
        err = f"[generation error: {e}]"
        yield sse_chunk(cid, model, created, {"content": err}, None)
        yield sse_chunk(cid, model, created, {}, "stop")
        yield "data: [DONE]\n\n"
        return

    # Chunk content (word-ish) so UI streams; Pi mainly needs terminal finish_reason
    if not text:
        text = ""
    # Prefer ~24-char chunks for smoother UI
    step = 24
    for i in range(0, len(text), step):
        piece = text[i : i + step]
        yield sse_chunk(cid, model, created, {"content": piece}, None)

    # CRITICAL: non-null finish_reason — Pi fails without this
    yield sse_chunk(cid, model, created, {}, "stop")
    yield "data: [DONE]\n\n"


@app.on_event("startup")
def _startup():
    load_ft_model()


@app.get("/health")
def health():
    return {
        "ok": _wrapper is not None,
        "model": _model_id,
        "adapter": ADAPTER_PATH,
        "base": MODEL_PATH,
    }


@app.get("/v1/models")
def list_models():
    now = int(time.time())
    return {
        "object": "list",
        "data": [
            {
                "id": "gemma4-e4b-ft",
                "object": "model",
                "created": now,
                "owned_by": "local-ft",
            },
        ],
    }


@app.post("/v1/chat/completions")
def chat_completions(req: ChatCompletionRequest):
    if _wrapper is None:
        raise HTTPException(503, "Model not loaded")

    # Pi always streams — must return SSE with finish_reason
    if req.stream:
        return StreamingResponse(
            stream_completion(req),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    prompt = messages_to_prompt(req.messages)
    max_tokens = req.max_tokens or DEFAULT_MAX_TOKENS
    temp = 0.0 if req.temperature is None else float(req.temperature)

    try:
        text = run_generate(prompt, max_tokens, temp)
    except Exception as e:
        raise HTTPException(500, f"generation failed: {e}") from e

    cid = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    return {
        "id": cid,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": req.model or _model_id,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        },
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=HOST)
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args()
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
OpenAI-compatible server for fine-tuned Gemma 4 MLX + LoRA (mlx-tune).

Pi provider: local-gemma4-ft → http://127.0.0.1:8088/v1
Single model: gemma4-e4b-ft

Hardening for long agent loops (2026-07-12):
  - honest context budget (max_seq_length) + prompt truncation
  - tool-turn vs answer-turn policy
  - tool-result / schema size caps
  - busy health + serial generate with wait
  - SSE keepalives during long MLX generate
  - tool-call recovery for wait-fluff / fake bash
"""

from __future__ import annotations

import argparse
import json
import os
import re
import threading
import time
import uuid
from typing import Any, Dict, Generator, List, Optional, Tuple

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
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
MAX_COMPLETION = int(os.environ.get("MAX_COMPLETION", "1536"))
TOOL_MAX_TOKENS = int(os.environ.get("TOOL_MAX_TOKENS", "384"))
MAX_SEQ_LENGTH = int(os.environ.get("MAX_SEQ_LENGTH", "4096"))
SAFETY_TOKENS = int(os.environ.get("SAFETY_TOKENS", "64"))
TOOL_RESULT_MAX_CHARS = int(os.environ.get("TOOL_RESULT_MAX_CHARS", "6000"))
TOOL_CATALOG_MAX_CHARS = int(os.environ.get("TOOL_CATALOG_MAX_CHARS", "1500"))
FALLBACK_PATH_LIMIT = int(os.environ.get("FALLBACK_PATH_LIMIT", "3"))
BUSY_WAIT_S = float(os.environ.get("BUSY_WAIT_S", "180"))
KEEPALIVE_S = float(os.environ.get("KEEPALIVE_S", "2.0"))
MODEL_READY_WAIT_S = float(os.environ.get("MODEL_READY_WAIT_S", "120"))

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
_model_status = "starting"  # starting | loading | ready | error
_model_error: Optional[str] = None
_model_lock = threading.Lock()
_load_lock = threading.Lock()
_load_started = False
_inflight_id: Optional[str] = None
_inflight_started: float = 0.0

TOOL_INSTRUCTION = """You are a coding agent with tools. You MUST use tools to read files or run commands — never pretend.

CRITICAL: Never say "I have requested", "I am waiting for tool output", "please wait", or "I will read next".
Those phrases mean the turn failed. Instead, output a tool call immediately.

When you need a tool, output ONLY one or more blocks in this exact format (no markdown fences, no other text):

call tool name <tool_name>
arguments <json object>

Example:
call tool name read
arguments {"path": "/Users/me/file.py"}

Example bash:
call tool name bash
arguments {"command": "ls -la"}

If the user gives multiple file paths, emit one call tool block per file in the SAME reply.
After tool results arrive in the next turn, then write your analysis in plain text.

CRITICAL path rules:
- Always follow the LATEST user message for which files to read.
- Honor extension intent generically (any types): e.g. ".txt not .mp3", "only .json", "files ending .csv".
- Never re-open earlier task files once the user changed the task or file type.
- Expand short paths: /gutchapa/... means /Users/gutchapa/...
"""

TOOL_TURN_FOOTER = (
    "\n\n[SYSTEM] This is a TOOL TURN. Output only call tool blocks. No prose. No waiting.\n"
)
ANSWER_TURN_FOOTER = (
    "\n\n[SYSTEM] Tool results are above. Answer the LATEST user request now using these results. "
    "Do not switch back to older file tasks. Only call tools if the latest request still needs data.\n"
)


def load_ft_model():
    global _wrapper, _processor, _model_status, _model_error
    _model_status = "loading"
    _model_error = None
    t0 = time.time()
    try:
        import mlx.core as mx
        from mlx_tune import FastVisionModel

        try:
            mx.set_cache_limit(64 * 1024 * 1024)
        except Exception:
            pass

        print(f"Loading VLM={MODEL_PATH} max_seq_length={MAX_SEQ_LENGTH}", flush=True)
        _wrapper, _processor = FastVisionModel.from_pretrained(
            MODEL_PATH,
            max_seq_length=MAX_SEQ_LENGTH,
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
        _model_status = "ready"
        print(f"Model ready in {time.time() - t0:.1f}s.", flush=True)
    except Exception as e:
        _model_status = "error"
        _model_error = str(e)
        _wrapper = None
        _processor = None
        print(f"Model load FAILED after {time.time() - t0:.1f}s: {e}", flush=True)
        raise


def _start_model_load_background():
    global _load_started
    with _load_lock:
        if _load_started:
            return
        _load_started = True

    def _run():
        try:
            load_ft_model()
        except Exception:
            pass

    threading.Thread(target=_run, name="gemma4-ft-load", daemon=True).start()
    print("HTTP server accepting connections; model loading in background...", flush=True)


def wait_for_model(timeout_s: float = MODEL_READY_WAIT_S) -> bool:
    deadline = time.time() + max(0.0, timeout_s)
    while time.time() < deadline:
        if _wrapper is not None and _model_status == "ready":
            return True
        if _model_status == "error":
            return False
        time.sleep(0.25)
    return _wrapper is not None and _model_status == "ready"


def require_model():
    if _wrapper is not None and _model_status == "ready":
        return
    if _model_status == "error":
        raise HTTPException(
            503,
            f"Model failed to load: {_model_error}. Check gemma4_ft_server.log",
        )
    print(f"[gen] waiting for model (status={_model_status}) up to {MODEL_READY_WAIT_S}s...", flush=True)
    if wait_for_model(MODEL_READY_WAIT_S):
        return
    if _model_status == "error":
        raise HTTPException(503, f"Model failed to load: {_model_error}")
    raise HTTPException(
        503,
        f"Model still loading after {MODEL_READY_WAIT_S:.0f}s (status={_model_status}). "
        "Retry in a few seconds — LaunchAgent restarts need ~20–40s for MLX load.",
    )


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="allow")
    role: str
    content: Any = None
    tool_calls: Optional[Any] = None
    tool_call_id: Optional[str] = None
    name: Optional[str] = None


class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    model: Optional[str] = None
    messages: List[ChatMessage] = Field(default_factory=list)
    max_tokens: Optional[int] = None
    temperature: Optional[float] = 0.7
    top_p: Optional[float] = 1.0
    stream: Optional[bool] = False
    stop: Optional[Any] = None
    tools: Optional[List[Any]] = None
    tool_choice: Optional[Any] = None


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


def _truncate_middle(text: str, max_chars: int) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    head = max_chars // 2
    tail = max_chars - head - 40
    if tail < 20:
        return text[:max_chars] + "\n…[truncated]"
    return (
        text[:head]
        + f"\n…[truncated {len(text) - head - tail} chars]…\n"
        + text[-tail:]
    )


def _tools_catalog(tools: Optional[List[Any]]) -> str:
    if not tools:
        return ""
    compact = len(tools) > 4
    lines = ["Available tools:"]
    for t in tools:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if t.get("type") == "function" else t
        if not isinstance(fn, dict):
            continue
        name = fn.get("name") or "?"
        desc = (fn.get("description") or "").strip().replace("\n", " ")
        if len(desc) > 120:
            desc = desc[:117] + "..."
        params = fn.get("parameters") or {}
        required = []
        if isinstance(params, dict):
            required = list(params.get("required") or [])
            props = params.get("properties") or {}
            if not required and isinstance(props, dict):
                required = list(props.keys())[:6]
        lines.append(f"- {name}: {desc}")
        if required:
            lines.append(f"  args: {', '.join(required)}")
        if not compact and isinstance(params, dict) and params:
            try:
                blob = json.dumps(params, ensure_ascii=False)
            except Exception:
                blob = str(params)
            if len(blob) > 280:
                blob = blob[:277] + "..."
            lines.append(f"  parameters: {blob}")
    catalog = "\n".join(lines)
    if len(catalog) > TOOL_CATALOG_MAX_CHARS:
        catalog = catalog[: TOOL_CATALOG_MAX_CHARS - 20] + "\n…[tools truncated]"
    return catalog


def _format_assistant_with_tools(m: ChatMessage) -> str:
    text = _content_to_text(m.content).strip()
    parts = []
    if text:
        parts.append(text)
    tcs = m.tool_calls or []
    if isinstance(tcs, list):
        for tc in tcs:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            name = fn.get("name") or tc.get("name") or "unknown"
            args = fn.get("arguments") or tc.get("arguments") or "{}"
            if not isinstance(args, str):
                try:
                    args = json.dumps(args, ensure_ascii=False)
                except Exception:
                    args = str(args)
            parts.append(f"call tool name {name}\narguments {args}")
    return "\n\n".join(parts).strip()


def _is_tool_result_message(m: ChatMessage) -> bool:
    role = (m.role or "").lower()
    if role in ("tool", "toolresult", "function"):
        return True
    text = _content_to_text(m.content)
    return text.lstrip().startswith("[tool_result")


def detect_turn_kind(messages: List[ChatMessage], tools: Optional[List[Any]]) -> str:
    """Return 'tool' | 'answer' | 'chat'."""
    if not tools:
        return "chat"
    for m in reversed(messages or []):
        role = (m.role or "").lower()
        if role == "system":
            continue
        if _is_tool_result_message(m):
            return "answer"
        if role == "assistant":
            # previous assistant without tool results → still may need tools
            return "tool"
        if role == "user":
            return "tool"
    return "tool"


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    # Prefer processor tokenizer when available
    try:
        if _processor is not None:
            tok = getattr(_processor, "tokenizer", None) or _processor
            if hasattr(tok, "encode"):
                ids = tok.encode(text)
                if isinstance(ids, list):
                    return max(1, len(ids))
                if hasattr(ids, "__len__"):
                    return max(1, len(ids))
    except Exception:
        pass
    return max(1, (len(text) + 3) // 4)


def messages_to_chat(
    messages: List[ChatMessage],
    tools: Optional[List[Any]] = None,
    turn_kind: str = "chat",
) -> List[Dict[str, str]]:
    chat: List[Dict[str, str]] = []
    system_bits: List[str] = []

    catalog = _tools_catalog(tools)
    if catalog:
        system_bits.append(TOOL_INSTRUCTION)
        system_bits.append(catalog)

    for m in messages:
        role = (m.role or "user").lower()

        if role == "system":
            text = _content_to_text(m.content).strip()
            if text:
                system_bits.append(text)
            continue

        if role in ("tool", "toolresult", "function") or _is_tool_result_message(m):
            tid = m.tool_call_id or m.name or "tool"
            text = _truncate_middle(_content_to_text(m.content).strip(), TOOL_RESULT_MAX_CHARS)
            chat.append({
                "role": "user",
                "content": f"[tool_result id={tid}]\n{text}",
            })
            continue

        if role == "assistant":
            text = _format_assistant_with_tools(m)
            if not text and not m.tool_calls:
                continue
            chat.append({"role": "assistant", "content": text or ""})
            continue

        text = _content_to_text(m.content).strip()
        if not text:
            continue
        chat.append({"role": "user", "content": text})

    if turn_kind == "tool":
        system_bits.append(TOOL_TURN_FOOTER.strip())
    elif turn_kind == "answer":
        system_bits.append(ANSWER_TURN_FOOTER.strip())

    if system_bits:
        sys_blob = "\n\n".join(system_bits)
        if chat and chat[0]["role"] == "user":
            chat[0]["content"] = sys_blob + "\n\n" + chat[0]["content"]
        else:
            chat.insert(0, {"role": "user", "content": sys_blob})

    if not chat:
        chat = [{"role": "user", "content": "Hello"}]
    return chat


def chat_to_prompt(chat: List[Dict[str, str]]) -> str:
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


def truncate_chat_for_budget(
    chat: List[Dict[str, str]],
    max_prompt_tokens: int,
) -> Tuple[List[Dict[str, str]], bool]:
    """Keep head (system-ish first user) + recent messages within token budget."""
    if max_prompt_tokens < 128:
        max_prompt_tokens = 128

    def tok_sum(msgs: List[Dict[str, str]]) -> int:
        return estimate_tokens(chat_to_prompt(msgs))

    if tok_sum(chat) <= max_prompt_tokens:
        return chat, False

    if len(chat) <= 2:
        # shrink last content
        out = [dict(x) for x in chat]
        out[-1]["content"] = _truncate_middle(out[-1]["content"], max(500, max_prompt_tokens * 2))
        return out, True

    head = [chat[0]]
    tail = chat[1:]
    # drop from oldest of tail until fits
    dropped = 0
    while tail and tok_sum(head + tail) > max_prompt_tokens:
        if len(tail) == 1:
            tail[0] = dict(tail[0])
            # progressive shrink
            cur = tail[0]["content"]
            if len(cur) < 200:
                break
            tail[0]["content"] = _truncate_middle(cur, max(200, len(cur) // 2))
            dropped += 1
            if tok_sum(head + tail) <= max_prompt_tokens:
                break
            continue
        tail = tail[1:]
        dropped += 1

    stub = {
        "role": "user",
        "content": f"[truncated {dropped} earlier messages to fit context budget]",
    }
    out = head + [stub] + tail
    # if still over, shrink last
    while tok_sum(out) > max_prompt_tokens and out:
        out[-1] = dict(out[-1])
        c = out[-1]["content"]
        if len(c) < 120:
            if len(out) > 2:
                out.pop(1)  # drop stub or early
            else:
                break
        else:
            out[-1]["content"] = _truncate_middle(c, max(100, len(c) // 2))
    return out, True


def build_prompt(
    messages: List[ChatMessage],
    tools: Optional[List[Any]],
    max_tokens: int,
    turn_kind: str,
) -> Tuple[str, int, bool, int]:
    chat = messages_to_chat(messages, tools=tools, turn_kind=turn_kind)
    max_prompt_tokens = max(256, MAX_SEQ_LENGTH - max_tokens - SAFETY_TOKENS)
    chat, truncated = truncate_chat_for_budget(chat, max_prompt_tokens)
    prompt = chat_to_prompt(chat)
    est = estimate_tokens(prompt)
    # hard char backstop
    hard_chars = max_prompt_tokens * 5
    if len(prompt) > hard_chars:
        prompt = prompt[:hard_chars] + "\n…[hard truncated]"
        truncated = True
        est = estimate_tokens(prompt)
    return prompt, est, truncated, max_prompt_tokens


def clamp_max_tokens(req_max: Optional[int], turn_kind: str) -> int:
    base = req_max if req_max is not None else DEFAULT_MAX_TOKENS
    base = max(16, int(base))
    base = min(base, MAX_COMPLETION, DEFAULT_MAX_TOKENS if turn_kind != "tool" else max(DEFAULT_MAX_TOKENS, TOOL_MAX_TOKENS))
    if turn_kind == "tool":
        base = min(base, TOOL_MAX_TOKENS)
    # never exceed seq budget headroom
    base = min(base, max(16, MAX_SEQ_LENGTH - SAFETY_TOKENS - 128))
    return base


def acquire_generate(req_id: str, wait_s: float = BUSY_WAIT_S) -> float:
    """Acquire model lock with timeout. Returns seconds waited. Raises 503 on timeout."""
    global _inflight_id, _inflight_started
    t0 = time.time()
    deadline = t0 + max(0.0, wait_s)
    while True:
        got = _model_lock.acquire(timeout=min(0.5, max(0.05, deadline - time.time())))
        if got:
            waited = time.time() - t0
            _inflight_id = req_id
            _inflight_started = time.time()
            return waited
        if time.time() >= deadline:
            raise HTTPException(
                503,
                f"Model busy with {_inflight_id}; waited {wait_s:.0f}s. Retry shortly.",
            )


def release_generate():
    global _inflight_id, _inflight_started
    _inflight_id = None
    _inflight_started = 0.0
    try:
        _model_lock.release()
    except RuntimeError:
        pass


def run_generate(prompt: str, max_tokens: int, temperature: float, req_id: str) -> Tuple[str, float]:
    waited = acquire_generate(req_id)
    try:
        text = _wrapper.generate(
            prompt=prompt,
            max_tokens=max_tokens,
            temperature=temperature,
            verbose=False,
        )
    finally:
        release_generate()
    if not isinstance(text, str):
        text = str(text)
    return text, waited


def run_generate_with_keepalive(
    prompt: str,
    max_tokens: int,
    temperature: float,
    req_id: str,
) -> Generator[Any, None, Tuple[str, float]]:
    """
    Yields ("keepalive", None) while waiting for the model lock; then runs
    MLX generate on *this* thread (MLX is not safe across worker threads —
    "Already borrowed" otherwise). Returns (text, waited).
    """
    global _inflight_id, _inflight_started
    # Wait for lock with keepalive ticks (do not generate on another thread).
    t0 = time.time()
    deadline = t0 + max(0.0, BUSY_WAIT_S)
    while True:
        got = _model_lock.acquire(timeout=min(KEEPALIVE_S, max(0.05, deadline - time.time())))
        if got:
            break
        if time.time() >= deadline:
            raise HTTPException(
                503,
                f"Model busy with {_inflight_id}; waited {BUSY_WAIT_S:.0f}s. Retry shortly.",
            )
        yield ("keepalive", None)

    waited = time.time() - t0
    _inflight_id = req_id
    _inflight_started = time.time()
    try:
        text = _wrapper.generate(
            prompt=prompt,
            max_tokens=max_tokens,
            temperature=temperature,
            verbose=False,
        )
        if not isinstance(text, str):
            text = str(text)
        return (text, waited)
    finally:
        release_generate()


def _try_parse_json_object(s: str) -> Optional[dict]:
    s = (s or "").strip()
    if not s:
        return None
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    start = s.find("{")
    end = s.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = json.loads(s[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return None


def _known_tool_names(tools: Optional[List[Any]]) -> set:
    names = set()
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if t.get("type") == "function" else t
        if isinstance(fn, dict) and fn.get("name"):
            names.add(str(fn["name"]))
    names.update({"read", "bash", "edit", "write", "grep", "find", "ls"})
    return names


# Any absolute path ending in .<ext> (generic — not a fixed allowlist of extensions)
_FILE_PATH_RE = re.compile(
    r"(/[^\s`\"'<>\[\]{},]+\.[A-Za-z0-9]{1,12})"
)
# Bare filenames with an extension (csv, txt, mp3, …)
_BARE_FILE_RE = re.compile(
    r"\b([A-Za-z0-9][A-Za-z0-9_.-]*\.[A-Za-z0-9]{1,12})\b",
)
_WAIT_RE = re.compile(
    r"(?i)\b("
    r"waiting for(?: the)? tool|"
    r"i have requested|"
    r"i(?:'| a)?m waiting|"
    r"please wait|"
    r"once i (?:have|get) (?:the )?(?:output|result)|"
    r"will (?:then )?read the|"
    r"proceed with my analysis|"
    r"tool output to proceed|"
    r"requested to read"
    r")\b"
)


def _extract_file_paths(text: str) -> List[str]:
    if not text:
        return []
    paths = _FILE_PATH_RE.findall(text)
    out: List[str] = []
    seen = set()
    for p in paths:
        p = p.rstrip(".,;:)")
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def _normalize_path(path: str) -> str:
    """Fix common user path typos for this machine."""
    path = path.strip().rstrip(".,;:)")
    # /gutchapa/... → /Users/gutchapa/...
    if path.startswith("/gutchapa/"):
        path = "/Users" + path
    elif path.startswith("Users/gutchapa/"):
        path = "/" + path
    elif path.startswith("~/"):
        home = os.environ.get("HOME", "/Users/gutchapa")
        path = home + path[1:]
    return path


def _extract_ext_prefs(text: str) -> Tuple[Optional[set], Optional[set]]:
    """
    Parse *generic* user intent about extensions, e.g.:
      'files ending .csv not .py'
      'only .txt'
      'do not open mp3'
      '.json files please'
    Returns (prefer_exts, exclude_exts) without dots. No domain hardcoding.
    """
    prefer: set = set()
    exclude: set = set()
    low = (text or "").lower()

    # exclude: "not .py" / "not py" / "don't open .mp3" / "no .wav files"
    for m in re.finditer(
        r"\b(?:not|no|dont|don't|never|skip|ignore|exclude)\s+"
        r"(?:open\s+|read\s+|use\s+|any\s+)?\.?([a-z0-9]{1,12})\b",
        low,
    ):
        exclude.add(m.group(1))
    for m in re.finditer(r"\bnot\s+\.([a-z0-9]{1,12})\b", low):
        exclude.add(m.group(1))

    # prefer: "files ending in csv" / ".txt files" / "only json"
    for m in re.finditer(
        r"files?\s+ending\s+(?:in\s+|with\s+)?\.?([a-z0-9]{1,12})",
        low,
    ):
        prefer.add(m.group(1))
    for m in re.finditer(r"\b(?:only|just|prefer)\s+\.?([a-z0-9]{1,12})\b", low):
        prefer.add(m.group(1))
    for m in re.finditer(r"\.([a-z0-9]{1,12})\s+files?\b", low):
        prefer.add(m.group(1))
    # bare ".csv" / ".txt" tokens when talking about file types
    for m in re.finditer(r"(?<![a-z0-9])\.([a-z0-9]{1,12})(?![a-z0-9])", low):
        ext = m.group(1)
        # skip obvious non-file-type tokens
        if ext in {"com", "org", "net", "io", "ai"}:
            continue
        if any(k in low for k in ("file", "ending", "read", "open", "not", "only", "just")):
            # if also excluded later, prefer loses — apply exclude after
            if ext not in exclude:
                # only add as prefer if user framed it as the target type
                if re.search(
                    rf"(?:ending|only|just|prefer|read|open|analyse|analyze|use).{{0,24}}\.{ext}\b"
                    rf"|\.{ext}\s+files?\b"
                    rf"|files?.{{0,16}}\.{ext}\b",
                    low,
                ):
                    prefer.add(ext)

    # "not X" wins over prefer for the same ext
    prefer -= exclude
    return (prefer or None), (exclude or None)


def _filter_paths_by_ext(
    paths: List[str],
    prefer: Optional[set],
    exclude: Optional[set],
) -> List[str]:
    out = []
    for path in paths:
        ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
        if exclude and ext in exclude:
            continue
        if prefer and ext not in prefer:
            continue
        out.append(path)
    return out


def _paths_from_text(text: str) -> List[str]:
    paths: List[str] = []
    seen = set()
    for raw in _extract_file_paths(text) + _BARE_FILE_RE.findall(text or ""):
        pth = _normalize_path(raw if raw.startswith("/") or raw.startswith("~") or raw.startswith("Users/") else raw)
        # bare relative names stay as-is (caller may join with dir)
        if not pth.startswith("/") and not pth.startswith("Users"):
            # keep basename for later join if directory mentioned
            pth = raw
        pth = _normalize_path(pth) if pth.startswith("/") or pth.startswith("~") or pth.startswith("Users") else pth
        if pth not in seen:
            seen.add(pth)
            paths.append(pth)
    # directory + bare csv names: "Acct_....csv in /Users/gutchapa/Bank/"
    dir_m = re.search(r"((?:/Users|/gutchapa)[^\s`'\"]+/)", text or "")
    if dir_m:
        base = _normalize_path(dir_m.group(1).rstrip("/") + "/")
        base = base.rstrip("/")
        for m in _BARE_FILE_RE.finditer(text or ""):
            name = m.group(1)
            if "/" in name:
                continue
            full = f"{base}/{name}"
            if full not in seen:
                seen.add(full)
                paths.append(full)
    return paths


def _paths_from_messages(
    messages: Optional[List[ChatMessage]],
    *,
    latest_user_only: bool = False,
) -> List[str]:
    """Extract paths. Prefer latest user message for recovery (avoids stale .py history)."""
    paths: List[str] = []
    seen = set()
    prefer = exclude = None

    msgs = list(messages or [])
    if latest_user_only:
        for m in reversed(msgs):
            if (m.role or "").lower() == "user":
                text = _content_to_text(m.content)
                prefer, exclude = _extract_ext_prefs(text)
                for pth in _paths_from_text(text):
                    if pth not in seen:
                        seen.add(pth)
                        paths.append(pth)
                paths = _filter_paths_by_ext(paths, prefer, exclude)
                return paths
        return []

    for m in msgs:
        if (m.role or "").lower() not in ("user", "system"):
            continue
        text = _content_to_text(m.content)
        p_pref, p_exc = _extract_ext_prefs(text)
        if p_pref or p_exc:
            prefer, exclude = p_pref, p_exc
        for pth in _paths_from_text(text):
            if pth not in seen:
                seen.add(pth)
                paths.append(pth)
    return _filter_paths_by_ext(paths, prefer, exclude)


def _tool_call_path(tc: Dict[str, Any]) -> Optional[str]:
    fn = tc.get("function") or {}
    args = fn.get("arguments") or "{}"
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            return None
    if not isinstance(args, dict):
        return None
    path = args.get("path") or args.get("file")
    return str(path) if path else None


def _latest_user_text(messages: Optional[List[ChatMessage]]) -> str:
    for m in reversed(list(messages or [])):
        if (m.role or "").lower() == "user":
            return _content_to_text(m.content)
    return ""


def _rewrite_tool_call_path(tc: Dict[str, Any], new_path: str) -> Dict[str, Any]:
    """Return a copy of tool call with path rewritten (and normalized)."""
    out = json.loads(json.dumps(tc))  # deep-ish copy via json
    fn = out.setdefault("function", {})
    args = fn.get("arguments") or "{}"
    if isinstance(args, str):
        try:
            ad = json.loads(args)
        except Exception:
            ad = {}
    else:
        ad = dict(args) if isinstance(args, dict) else {}
    if "path" in ad or "file" not in ad:
        ad["path"] = new_path
    else:
        ad["file"] = new_path
    fn["arguments"] = json.dumps(ad, ensure_ascii=False)
    return out


def _successful_read_basenames(messages: Optional[List[ChatMessage]]) -> set:
    """
    Basenames that already have a non-error tool result in this conversation.
    Used to stop re-read loops after files were successfully loaded.
    """
    ok: set = set()
    # Walk messages in order; pair loosely by scanning tool results for ENOENT
    # and assistant toolCalls for paths.
    pending: List[str] = []
    for m in list(messages or []):
        role = (m.role or "").lower()
        if role == "assistant" and m.tool_calls:
            for tc in m.tool_calls if isinstance(m.tool_calls, list) else []:
                if not isinstance(tc, dict):
                    continue
                p = _tool_call_path(tc)
                if p:
                    pending.append(_normalize_path(p))
        # also content toolCall blocks
        content = m.content
        if role == "assistant" and isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") in ("toolCall", "tool_use"):
                    # pi internal shape: name + arguments
                    args = part.get("arguments") or part.get("input") or {}
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except Exception:
                            args = {}
                    if isinstance(args, dict) and args.get("path"):
                        pending.append(_normalize_path(str(args["path"])))
        if role in ("tool", "toolresult", "function") or _is_tool_result_message(m):
            text = _content_to_text(m.content)
            err = bool(
                re.search(r"(?i)ENOENT|no such file|not found|does not exist", text)
            )
            # consume one pending path if available
            if pending:
                p = pending.pop(0)
                base = p.rsplit("/", 1)[-1].lower()
                if not err and text.strip():
                    ok.add(base)
            else:
                # no pending — can't map; skip
                pass
    return ok


def enforce_latest_user_file_intent(
    messages: Optional[List[ChatMessage]],
    content: str,
    tool_calls: List[Dict[str, Any]],
) -> Tuple[str, List[Dict[str, Any]]]:
    """
    Generic guard from the *latest user message* only:

    - extension prefer / exclude  (e.g. ".txt not .mp3")
    - explicit paths / basenames the user named
    - ALWAYS normalize /gutchapa → /Users/gutchapa on tool paths
    - do NOT re-read basenames that already have successful tool results
      (breaks the success → wrong-path ENOENT → force-reread loop)

    No domain hardcoding.
    """
    latest = _latest_user_text(messages)
    prefer, exclude = _extract_ext_prefs(latest)
    latest_paths = _paths_from_messages(messages, latest_user_only=True)
    latest_abs = [p for p in latest_paths if p.startswith("/")]
    latest_bases = {p.rsplit("/", 1)[-1].lower() for p in latest_paths if "." in p}
    already_ok = _successful_read_basenames(messages)

    def path_allowed(path_n: str) -> bool:
        ext = path_n.rsplit(".", 1)[-1].lower() if "." in path_n else ""
        base = path_n.rsplit("/", 1)[-1].lower()
        if exclude and ext in exclude:
            return False
        if prefer and ext not in prefer:
            return False
        if latest_abs or latest_bases:
            if any(path_n == lp for lp in latest_abs):
                return True
            if base in latest_bases:
                return True
            for lp in latest_abs:
                parent = lp.rsplit("/", 1)[0] + "/"
                if path_n.startswith(parent):
                    if exclude and ext in exclude:
                        return False
                    if prefer and ext not in prefer:
                        return False
                    return True
            return False
        return True

    # Prefer absolute canonical path for a basename from latest_abs
    def canonical_for(path_n: str) -> str:
        base = path_n.rsplit("/", 1)[-1]
        for lp in latest_abs:
            if lp.rsplit("/", 1)[-1] == base:
                return lp
        return path_n

    kept: List[Dict[str, Any]] = []
    dropped: List[str] = []
    rewritten = 0
    for tc in tool_calls or []:
        name = ((tc.get("function") or {}).get("name") or "").lower()
        path = _tool_call_path(tc)
        if name != "read" or not path:
            kept.append(tc)
            continue
        path_n = _normalize_path(path)
        path_n = canonical_for(path_n)
        base = path_n.rsplit("/", 1)[-1].lower()

        # Already have this file's content — do not re-read (loop breaker)
        if base in already_ok:
            dropped.append(path_n + " [already-have]")
            continue

        if not path_allowed(path_n):
            dropped.append(path_n)
            continue

        # Rewrite tool call if path was normalized/canonicalized
        orig = _normalize_path(path) if path else path
        if path_n != path:
            kept.append(_rewrite_tool_call_path(tc, path_n))
            rewritten += 1
        else:
            kept.append(tc)

    if dropped:
        print(
            f"[gen] BLOCKED tool paths (prefer={prefer} exclude={exclude} "
            f"already_ok={sorted(already_ok)}): {dropped}",
            flush=True,
        )
    if rewritten:
        print(f"[gen] rewritten {rewritten} tool path(s) to canonical form", flush=True)

    # Only force-read if we still need files the user asked for that we don't have yet
    missing_abs = [
        p for p in latest_abs
        if p.rsplit("/", 1)[-1].lower() not in already_ok
    ]
    if not kept and missing_abs:
        forced = []
        for path in missing_abs[:FALLBACK_PATH_LIMIT]:
            ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
            if exclude and ext in exclude:
                continue
            if prefer and ext not in prefer:
                continue
            forced.append({
                "id": f"call_{uuid.uuid4().hex[:12]}",
                "type": "function",
                "function": {
                    "name": "read",
                    "arguments": json.dumps({"path": path}, ensure_ascii=False),
                },
            })
        if forced:
            print(
                f"[gen] forced missing latest-user paths: "
                f"{[_tool_call_path(x) for x in forced]}",
                flush=True,
            )
            return "", forced

    # If we already have all requested files, strip "need to read again" loops
    if already_ok and latest_bases and latest_bases.issubset(already_ok):
        if kept:
            print(
                f"[gen] suppressing re-reads; already have {sorted(already_ok)}",
                flush=True,
            )
            kept = []
        if content and re.search(
            r"(?i)(only .+ provided|need to read|does not exist|unable to find|"
            r"ENOENT|read the second|only the content of the first)",
            content,
        ):
            content = (
                "Both requested files are already available in the tool results above. "
                "I will analyze that data now without re-reading."
            )
            print("[gen] replaced re-read loop prose with analyze-now nudge", flush=True)

    # Scrub assistant prose that re-targets excluded extensions / wrong basenames
    if content and (exclude or prefer or latest_bases or latest_abs):
        def line_ok(ln: str) -> bool:
            low = ln.lower()
            for ext in (exclude or set()):
                if re.search(rf"\.{re.escape(ext)}\b", low) and re.search(
                    r"(?i)user (has )?asked|need to read|compare|will read|open",
                    low,
                ):
                    return False
            if latest_bases:
                mentioned = set(re.findall(r"\b[\w.-]+\.[a-z0-9]{1,12}\b", low))
                if mentioned and not (mentioned & latest_bases):
                    if re.search(r"(?i)user (has )?asked|need to read|compare two", low):
                        return False
            return True

        new_lines = [ln for ln in content.splitlines() if line_ok(ln)]
        scrubbed = "\n".join(new_lines).strip()
        if scrubbed != content.strip():
            print("[gen] scrubbed wrong-task prose (generic intent)", flush=True)
            content = scrubbed

    return content, kept


def parse_tool_calls(
    text: str,
    tools: Optional[List[Any]] = None,
    fallback_paths: Optional[List[str]] = None,
    force_paths_if_empty: bool = False,
) -> Tuple[str, List[Dict[str, Any]]]:
    if not text:
        text = ""

    known = _known_tool_names(tools)
    found: List[Dict[str, Any]] = []
    consumed_spans: List[Tuple[int, int]] = []
    seen_keys: set = set()

    def add_call(name: str, args: dict, span: Tuple[int, int] = (0, 0)):
        name = (name or "").strip()
        if not name:
            return
        if name == "cat":
            name = "bash"
            path = args.get("path") or args.get("file")
            if path and "command" not in args:
                args = {"command": f"cat {path}"}
        key = (name, json.dumps(args or {}, sort_keys=True, ensure_ascii=False))
        if key in seen_keys:
            return
        seen_keys.add(key)
        call_id = f"call_{uuid.uuid4().hex[:12]}"
        found.append({
            "id": call_id,
            "type": "function",
            "function": {
                "name": name,
                "arguments": json.dumps(args or {}, ensure_ascii=False),
            },
        })
        consumed_spans.append(span)

    pat_call = re.compile(
        r"call\s+tool\s+name\s+([A-Za-z0-9_\-\.]+)\s*\n\s*arguments\s*(\{.*?\})",
        re.IGNORECASE | re.DOTALL,
    )
    for m in pat_call.finditer(text):
        args = _try_parse_json_object(m.group(2)) or {}
        add_call(m.group(1), args, m.span())

    pat_xml = re.compile(
        r"<tool_call>\s*(\{.*?\})\s*</tool_call>",
        re.IGNORECASE | re.DOTALL,
    )
    for m in pat_xml.finditer(text):
        obj = _try_parse_json_object(m.group(1)) or {}
        name = obj.get("name") or obj.get("tool") or ""
        args = obj.get("arguments") or obj.get("parameters") or obj.get("args") or {}
        if isinstance(args, str):
            args = _try_parse_json_object(args) or {"raw": args}
        add_call(str(name), args if isinstance(args, dict) else {}, m.span())

    pat_invoke = re.compile(
        r"invoke\s+([A-Za-z0-9_\-\.]+)\s*(\{.*?\})",
        re.IGNORECASE | re.DOTALL,
    )
    for m in pat_invoke.finditer(text):
        args = _try_parse_json_object(m.group(2)) or {}
        add_call(m.group(1), args, m.span())

    if not found:
        pat_fence = re.compile(
            r"```(?:bash|sh|shell|zsh)?\s*\n(.*?)```",
            re.IGNORECASE | re.DOTALL,
        )
        for m in pat_fence.finditer(text):
            body = (m.group(1) or "").strip()
            if not body:
                continue
            first = body.splitlines()[0].strip()
            m_read = re.match(
                r"^(?:read|cat)\s+([\"']?)(.+?)\1\s*$",
                first,
                re.IGNORECASE,
            )
            if m_read:
                path = m_read.group(2).strip()
                if "/" in path or path.endswith((".py", ".ts", ".js", ".md", ".json", ".txt")):
                    add_call("read", {"path": path}, m.span())
                    continue
            cmd = body.strip()
            if cmd and not cmd.lower().startswith("call tool"):
                add_call("bash", {"command": cmd}, m.span())

    if not found:
        for m in re.finditer(
            r"(?m)^\s*(?:read|cat)\s+(/[^\s`\"']+)\s*$",
            text,
            re.IGNORECASE,
        ):
            add_call("read", {"path": m.group(1)}, m.span())

    wait_like = bool(_WAIT_RE.search(text))
    mentioned = _extract_file_paths(text)
    if not found and wait_like:
        for path in mentioned:
            add_call("read", {"path": path})
        if not found and fallback_paths:
            for path in fallback_paths[:FALLBACK_PATH_LIMIT]:
                add_call("read", {"path": path})
            print(
                f"[gen] recovery: wait-fluff → forced read {fallback_paths[:FALLBACK_PATH_LIMIT]}",
                flush=True,
            )

    if not found and wait_like and fallback_paths:
        for path in fallback_paths[:FALLBACK_PATH_LIMIT]:
            add_call("read", {"path": path})
        print(
            f"[gen] recovery: wait-fluff (no paths in reply) → forced read {fallback_paths[:FALLBACK_PATH_LIMIT]}",
            flush=True,
        )

    # Multi-file tool turn with no tools emitted: force reads
    if not found and force_paths_if_empty and fallback_paths and len(fallback_paths) >= 1:
        # Prefer absolute paths only (skip bare basenames that would ENOENT)
        abs_paths = [p for p in fallback_paths if p.startswith("/")]
        use = (abs_paths or fallback_paths)[:FALLBACK_PATH_LIMIT]
        for path in use:
            add_call("read", {"path": path})
        print(
            f"[gen] recovery: tool turn empty → forced read {use}",
            flush=True,
        )

    if not found:
        return text, []

    keep = list(text)
    for a, b in sorted(consumed_spans, reverse=True):
        if b > a:
            keep[a:b] = []
    remaining = "".join(keep)
    remaining = re.sub(r"```(?:bash|sh|shell|zsh)?\s*```", "", remaining, flags=re.I)
    remaining = re.sub(r"\n{3,}", "\n\n", remaining).strip()
    if found and (_WAIT_RE.search(remaining) or len(remaining) < 240):
        remaining = ""
    else:
        fluff = re.sub(
            r"(?i)(i will start|i'll start|please wait|i have requested|"
            r"let me read|first,? i'?ll read|working on it|"
            r"waiting for the tool).*$",
            "",
            remaining,
            flags=re.S,
        ).strip()
        if len(fluff) < 20 and found:
            remaining = ""
        elif fluff != remaining and found:
            remaining = fluff

    return remaining, found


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


def sse_comment(msg: str) -> str:
    # SSE comment lines are ignored by OpenAI clients / most parsers
    return f": {msg}\n\n"


def stream_completion(req: ChatCompletionRequest) -> Generator[str, None, None]:
    tools = req.tools
    turn_kind = detect_turn_kind(req.messages, tools)
    max_tokens = clamp_max_tokens(req.max_tokens, turn_kind)
    temp = 0.0 if req.temperature is None else float(req.temperature)
    if tools and temp > 0.35:
        temp = 0.25
    if turn_kind == "tool":
        temp = min(temp, 0.25)
    model = req.model or _model_id
    cid = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    created = int(time.time())
    t0 = time.time()

    yield sse_chunk(cid, model, created, {"role": "assistant", "content": ""}, None)

    try:
        require_model()
    except HTTPException as e:
        err = f"[model not ready: {e.detail}]"
        yield sse_chunk(cid, model, created, {"content": err}, None)
        yield sse_chunk(cid, model, created, {}, "stop")
        yield "data: [DONE]\n\n"
        return

    prompt, prompt_est, truncated, max_prompt_tokens = build_prompt(
        req.messages, tools, max_tokens, turn_kind
    )
    n_msgs = len(req.messages or [])
    n_tools = len(tools or [])
    # Prefer paths from the *latest user* message so old .py tasks don't override new .csv asks.
    fallback_paths = _paths_from_messages(req.messages, latest_user_only=True)
    if not fallback_paths:
        fallback_paths = _paths_from_messages(req.messages, latest_user_only=False)
    print(
        f"[gen] start id={cid} turn={turn_kind} msgs={n_msgs} tools={n_tools} "
        f"prompt_tokens_est={prompt_est} truncated={truncated} "
        f"max_prompt_tokens={max_prompt_tokens} max_tokens={max_tokens} temp={temp} "
        f"fallback_paths={fallback_paths[:4]}",
        flush=True,
    )

    text = ""
    waited = 0.0
    try:
        gen = run_generate_with_keepalive(prompt, max_tokens, temp, cid)
        while True:
            try:
                item = next(gen)
            except StopIteration as stop:
                text, waited = stop.value
                break
            if item and item[0] == "keepalive":
                yield sse_comment(f"keepalive t={time.time() - t0:.1f}s")
    except HTTPException as e:
        err = f"[busy: {e.detail}]"
        yield sse_chunk(cid, model, created, {"content": err}, None)
        yield sse_chunk(cid, model, created, {}, "stop")
        yield "data: [DONE]\n\n"
        return
    except Exception as e:
        dt = time.time() - t0
        print(f"[gen] ERROR id={cid} after {dt:.1f}s: {e}", flush=True)
        err = f"[generation error: {e}]"
        yield sse_chunk(cid, model, created, {"content": err}, None)
        yield sse_chunk(cid, model, created, {}, "stop")
        yield "data: [DONE]\n\n"
        return

    if not text:
        text = ""

    force = turn_kind == "tool" and len(fallback_paths) >= 1
    content, tool_calls = parse_tool_calls(
        text,
        tools=tools,
        fallback_paths=fallback_paths,
        force_paths_if_empty=force,
    )
    content, tool_calls = enforce_latest_user_file_intent(
        req.messages, content, tool_calls
    )
    dt = time.time() - t0
    print(
        f"[gen] done id={cid} turn={turn_kind} elapsed={dt:.1f}s busy_wait_s={waited:.2f} "
        f"out_chars={len(text)} tools={len(tool_calls)} truncated={truncated} "
        f"preview={text[:100]!r}",
        flush=True,
    )
    if tool_calls:
        for tc in tool_calls:
            fn = tc.get("function") or {}
            print(
                f"[gen] tool_call name={fn.get('name')} args={fn.get('arguments')}",
                flush=True,
            )

    step = 24
    for i in range(0, len(content), step):
        piece = content[i : i + step]
        yield sse_chunk(cid, model, created, {"content": piece}, None)

    if tool_calls:
        for idx, tc in enumerate(tool_calls):
            fn = tc.get("function") or {}
            yield sse_chunk(
                cid,
                model,
                created,
                {
                    "tool_calls": [
                        {
                            "index": idx,
                            "id": tc.get("id"),
                            "type": "function",
                            "function": {
                                "name": fn.get("name") or "",
                                "arguments": "",
                            },
                        }
                    ]
                },
                None,
            )
            yield sse_chunk(
                cid,
                model,
                created,
                {
                    "tool_calls": [
                        {
                            "index": idx,
                            "function": {
                                "arguments": fn.get("arguments") or "{}",
                            },
                        }
                    ]
                },
                None,
            )
        yield sse_chunk(cid, model, created, {}, "tool_calls")
    else:
        yield sse_chunk(cid, model, created, {}, "stop")

    yield "data: [DONE]\n\n"


@app.on_event("startup")
def _startup():
    _start_model_load_background()


@app.get("/health")
def health():
    busy = _model_lock.locked()
    age = (time.time() - _inflight_started) if busy and _inflight_started else 0.0
    return {
        "ok": _wrapper is not None and _model_status == "ready",
        "status": _model_status,
        "error": _model_error,
        "model": _model_id,
        "adapter": ADAPTER_PATH,
        "base": MODEL_PATH,
        "tool_calling": True,
        "max_seq_length": MAX_SEQ_LENGTH,
        "default_max_tokens": DEFAULT_MAX_TOKENS,
        "tool_max_tokens": TOOL_MAX_TOKENS,
        "busy": busy,
        "inflight_id": _inflight_id,
        "inflight_started_age_s": round(age, 2) if busy else 0,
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

    require_model()
    turn_kind = detect_turn_kind(req.messages, req.tools)
    max_tokens = clamp_max_tokens(req.max_tokens, turn_kind)
    temp = 0.0 if req.temperature is None else float(req.temperature)
    if req.tools and temp > 0.35:
        temp = 0.25
    cid = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    prompt, prompt_est, truncated, _ = build_prompt(
        req.messages, req.tools, max_tokens, turn_kind
    )
    print(
        f"[gen] nonstream id={cid} turn={turn_kind} prompt_tokens_est={prompt_est} "
        f"truncated={truncated} max_tokens={max_tokens}",
        flush=True,
    )
    try:
        text, waited = run_generate(prompt, max_tokens, temp, cid)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"generation failed: {e}") from e

    fb = _paths_from_messages(req.messages, latest_user_only=True)
    if not fb:
        fb = _paths_from_messages(req.messages, latest_user_only=False)
    force = turn_kind == "tool" and len(fb) >= 1
    content, tool_calls = parse_tool_calls(
        text,
        tools=req.tools,
        fallback_paths=fb,
        force_paths_if_empty=force,
    )
    content, tool_calls = enforce_latest_user_file_intent(
        req.messages, content, tool_calls
    )
    message: Dict[str, Any] = {"role": "assistant", "content": content or None}
    finish = "stop"
    if tool_calls:
        message["tool_calls"] = tool_calls
        finish = "tool_calls"
        if not content:
            message["content"] = None

    return {
        "id": cid,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": req.model or _model_id,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish,
            }
        ],
        "usage": {
            "prompt_tokens": prompt_est,
            "completion_tokens": 0,
            "total_tokens": prompt_est,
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

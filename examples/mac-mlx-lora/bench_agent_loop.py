#!/usr/bin/env python3
"""Agent-loop smoke test against local gemma4-e4b-ft OpenAI server."""

from __future__ import annotations

import json
import sys
import time
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8088"
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read",
            "description": "Read a file",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": "Run bash",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    },
]
PATHS = [
    "/Users/gutchapa/gemma4-rl-work/gemma4_dpo_train.py",
    "/Users/gutchapa/gemma4-rl-work/gemma4_grpo_train.py",
]


def post_chat(messages, stream=True, max_tokens=384):
    body = {
        "model": "gemma4-e4b-ft",
        "stream": stream,
        "max_tokens": max_tokens,
        "temperature": 0.2,
        "tools": TOOLS,
        "messages": messages,
    }
    req = urllib.request.Request(
        f"{BASE}/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer local"},
        method="POST",
    )
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=300) as r:
        if not stream:
            data = json.loads(r.read().decode())
            return data, time.time() - t0
        text_parts = []
        tool_names = []
        finish = None
        for raw in r:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line or line.startswith(":"):
                continue
            if not line.startswith("data: "):
                continue
            payload = line[6:]
            if payload == "[DONE]":
                break
            chunk = json.loads(payload)
            ch = (chunk.get("choices") or [{}])[0]
            if ch.get("finish_reason"):
                finish = ch["finish_reason"]
            delta = ch.get("delta") or {}
            if delta.get("content"):
                text_parts.append(delta["content"])
            for tc in delta.get("tool_calls") or []:
                fn = (tc.get("function") or {})
                if fn.get("name"):
                    tool_names.append(fn["name"])
        return {
            "finish_reason": finish,
            "content": "".join(text_parts),
            "tool_names": tool_names,
        }, time.time() - t0


def health():
    with urllib.request.urlopen(f"{BASE}/health", timeout=5) as r:
        return json.loads(r.read().decode())


def main():
    h = health()
    print("health:", json.dumps(h, indent=2))
    if not h.get("ok"):
        print("FAIL: server not ready")
        return 1

    # Turn A: multi-file tool turn
    user = (
        "Read both files with the read tool, then compare them:\n"
        + "\n".join(PATHS)
    )
    a, dt_a = post_chat([{"role": "user", "content": user}], max_tokens=384)
    print(f"\n=== turn A ({dt_a:.1f}s) ===")
    print("finish:", a.get("finish_reason"))
    print("tools:", a.get("tool_names"))
    print("content preview:", (a.get("content") or "")[:120])
    ok_a = a.get("finish_reason") == "tool_calls" and len(a.get("tool_names") or []) >= 1

    # Turn B: answer with injected tool results
    dpo = open(PATHS[0]).read()[:4000]
    grpo = open(PATHS[1]).read()[:4000]
    messages = [
        {"role": "user", "content": user},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_dpo",
                    "type": "function",
                    "function": {
                        "name": "read",
                        "arguments": json.dumps({"path": PATHS[0]}),
                    },
                },
                {
                    "id": "call_grpo",
                    "type": "function",
                    "function": {
                        "name": "read",
                        "arguments": json.dumps({"path": PATHS[1]}),
                    },
                },
            ],
        },
        {"role": "tool", "tool_call_id": "call_dpo", "content": dpo},
        {"role": "tool", "tool_call_id": "call_grpo", "content": grpo},
    ]
    b, dt_b = post_chat(messages, max_tokens=512)
    print(f"\n=== turn B ({dt_b:.1f}s) ===")
    print("finish:", b.get("finish_reason"))
    print("tools:", b.get("tool_names"))
    content = b.get("content") or ""
    print("content preview:", content[:300])
    wait_fluff = any(
        x in content.lower()
        for x in ("i am waiting", "i have requested", "please wait a moment")
    )
    ok_b = bool(content.strip()) and not wait_fluff and b.get("finish_reason") in (
        "stop",
        "tool_calls",
        None,
    )

    # Overflow truncation smoke (non-stream)
    long_msgs = [{"role": "user", "content": f"filler block {i} " + ("x" * 400)} for i in range(40)]
    long_msgs.append({"role": "user", "content": "Reply with exactly: ok"})
    try:
        data, dt_c = post_chat(long_msgs, stream=False, max_tokens=32)
        print(f"\n=== overflow nonstream ({dt_c:.1f}s) ===")
        print("finish:", data["choices"][0].get("finish_reason"))
        print("message:", str(data["choices"][0].get("message"))[:200])
        ok_c = True
    except Exception as e:
        print("overflow FAIL", e)
        ok_c = False

    print("\n=== SUMMARY ===")
    print("turn_A_tools", ok_a)
    print("turn_B_answer", ok_b)
    print("overflow", ok_c)
    return 0 if (ok_a and ok_b and ok_c) else 2


if __name__ == "__main__":
    raise SystemExit(main())

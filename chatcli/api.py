# -*- coding: utf-8 -*-
"""OpenAI 兼容端点的调用：拼请求体、发流式请求、解析 SSE。

`stream_chat` 必须通过 `api.stream_chat(...)` 调用（不要 `from .api import
stream_chat`），否则测试替换 `api.stream_chat` 会静默失效。
"""

from __future__ import annotations

import json

import requests

from . import config, sampling


def build_payload(messages: list[dict]) -> dict:
    payload: dict = {
        "model": config.MODEL,
        "messages": messages,
        "stream": True,
        "max_tokens": config.MAX_TOKENS,
        "chat_template_kwargs": {"enable_thinking": sampling.thinking()},
    }
    payload.update({k: v for k, v in sampling.active().items() if v is not None})
    if config.THINKING_EFFORT:
        payload["reasoning_effort"] = config.THINKING_EFFORT
    return payload


def stream_chat(messages: list[dict]):
    """向服务端发起流式请求，逐块 yield (kind, text)。

    kind: "reasoning" | "content" | "usage" | "finish"
    """
    payload = build_payload(messages)

    headers = {
        "Authorization": f"Bearer {config.API_KEY}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }

    with requests.post(
        f"{config.BASE_URL}/chat/completions",
        headers=headers,
        json=payload,
        stream=True,
        timeout=config.REQUEST_TIMEOUT,
    ) as resp:
        if resp.status_code >= 400:
            body = resp.text[:2000]
            raise RuntimeError(f"HTTP {resp.status_code}: {body}")

        for raw in resp.iter_lines(decode_unicode=False):
            if not raw:
                continue
            line = raw.decode("utf-8", errors="replace").strip()
            if line.startswith(":"):          # 心跳/注释行，如 ": heartbeat"
                continue
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break

            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue

            if isinstance(chunk.get("error"), dict):
                err = chunk["error"]
                raise RuntimeError(f"服务端错误 {err.get('code')}: {err.get('message')}")

            for choice in chunk.get("choices") or []:
                delta = choice.get("delta") or {}
                reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                if reasoning:
                    yield "reasoning", reasoning
                content = delta.get("content")
                if content:
                    yield "content", content
                if choice.get("finish_reason"):
                    yield "finish", choice["finish_reason"]

            if chunk.get("usage"):
                yield "usage", chunk["usage"]

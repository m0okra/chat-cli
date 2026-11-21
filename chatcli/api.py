# -*- coding: utf-8 -*-
"""OpenAI 兼容端点的调用：拼请求体、发流式请求、解析 SSE。

`stream_chat` 必须通过 `api.stream_chat(...)` 调用（不要 `from .api import
stream_chat`），否则测试替换 `api.stream_chat` 会静默失效。
"""

from __future__ import annotations

import json
import threading

import requests

from . import config, sampling


class ApiCancelled(Exception):
    """用户中断（Ctrl+C / Esc）。不是错误，`run_turn` 会当成 interrupted 处理。"""


# 当前生效的中断信号。用模块级而不是参数，是因为测试替换 `api.stream_chat` 时
# 用的还是单参数函数，加参数会让假实现当场失效。
_cancel: threading.Event | None = None


def set_cancel(event: threading.Event | None) -> None:
    global _cancel
    _cancel = event


def _check_cancel() -> None:
    if _cancel is not None and _cancel.is_set():
        raise ApiCancelled("cancelled")


def is_cancelled() -> bool:
    """给自检/自定义流式实现用：它们不经过本模块的 SSE 循环，得自己查一下。"""
    return _cancel is not None and _cancel.is_set()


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
            _check_cancel()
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

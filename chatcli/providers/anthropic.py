# -*- coding: utf-8 -*-
"""Anthropic messages 适配器。

要点：
- 系统提示词是顶层 `system`，不能留在 messages 里；
- 消息内容是 content block 数组，`assistant` 角色名不变；
- `max_tokens` 必填，思考预算用 preset 的 `thinking.budget` 原样下发；
- 思考开启时 `temperature` / `top_p` / `top_k` 一律不发（协议层不兼容）。
"""

from __future__ import annotations

from typing import Callable, Iterator

from .base import (
    ANTHROPIC_SAMPLING_KEYS,
    Context,
    Request,
    api_error,
    endpoint,
    headers,
    iter_sse,
    merge_same_role,
    pick_sampling,
    split_system,
)

ANTHROPIC_VERSION = "2023-06-01"


class AnthropicAdapter:
    name = "anthropic"
    sampling_keys = ANTHROPIC_SAMPLING_KEYS

    def build(self, ctx: Context) -> Request:
        system, rest = split_system(ctx.messages)
        messages = [
            {"role": message["role"], "content": [{"type": "text", "text": message["content"]}]}
            for message in merge_same_role(rest)
        ]

        body: dict = {
            "model": ctx.model,
            "max_tokens": ctx.max_tokens,
            "messages": messages,
            "stream": True,
        }
        if system:
            body["system"] = system

        if ctx.thinking:
            body["thinking"] = {"type": "enabled", "budget_tokens": ctx.thinking_budget}
        else:
            body.update(pick_sampling(ctx.sampling, self.sampling_keys))

        return Request(
            url=endpoint(ctx.base_url, "/messages"),
            headers=headers(**{
                "x-api-key": ctx.api_key,
                "anthropic-version": ANTHROPIC_VERSION,
            }),
            body=body,
        )

    def events(self, resp, check_cancel: Callable[[], None]) -> Iterator[tuple[str, object]]:
        prompt_tokens = 0
        completion_tokens = 0
        saw_usage = False

        for name, payload in iter_sse(resp, check_cancel):
            kind = payload.get("type")
            error = api_error(payload)
            if error is not None:
                raise error
            if kind == "error" or name == "error":
                # 有的事件名是 error 但负载里没有 error 字典，别静默吞掉
                raise RuntimeError(f"服务端错误: {payload}")

            if kind == "message_start":
                message = payload.get("message") or {}
                usage = message.get("usage") or {}
                prompt_tokens = int(usage.get("input_tokens") or 0)
                completion_tokens = int(usage.get("output_tokens") or 0)
                saw_usage = True
                continue

            if kind == "content_block_delta":
                delta = payload.get("delta") or {}
                if delta.get("type") == "thinking_delta" and delta.get("thinking"):
                    yield "reasoning", delta["thinking"]
                elif delta.get("type") == "text_delta" and delta.get("text"):
                    yield "content", delta["text"]
                continue

            if kind == "message_delta":
                delta = payload.get("delta") or {}
                if delta.get("stop_reason"):
                    yield "finish", delta["stop_reason"]
                usage = payload.get("usage") or {}
                if usage.get("output_tokens") is not None:
                    completion_tokens = int(usage["output_tokens"])
                    saw_usage = True
                continue

        if saw_usage:
            yield "usage", {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            }

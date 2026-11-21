# -*- coding: utf-8 -*-
"""OpenAI chat-completions 适配器（含 llama.cpp 方言）。

这是原有行为的一比一搬迁：`chat_template_kwargs.enable_thinking`、`reasoning_effort`
和整套 llama.cpp 采样参数照发，不做任何裁剪。

`reasoning_effort` 只在**思考开关开启**时下发：它对不少网关（如 MiniMax 系）是真正的
触发器，若关掉思考还带着它，`/think off` 就形同虚设。

关思考时的形状由 preset 的 `thinking.off` 决定，不能写死：
- `effort_none`（缺省）—— 发 `reasoning_effort:"none"`。DeepSeek 官方规定思考默认
  开启，且不认 `chat_template_kwargs.enable_thinking`，只能用这个显式关；
- `omit` —— 什么都不发。llama.cpp 系 / 省略 effort 即不思考的上游；
- `unsupported` —— 上游强制思考（MiniMax-M3.1-Flash）。线形状同 omit，
  由 UI 负责告知关不掉。
"""

from __future__ import annotations

from typing import Callable, Iterator

from .base import (
    LLAMA_CPP_SAMPLING_KEYS,
    Context,
    Request,
    api_error,
    endpoint,
    headers,
    iter_sse,
    pick_sampling,
)


class OpenAIAdapter:
    name = "openai"
    sampling_keys = LLAMA_CPP_SAMPLING_KEYS

    def build(self, ctx: Context) -> Request:
        body: dict = {
            "model": ctx.model,
            "messages": ctx.messages,
            "stream": True,
            "max_tokens": ctx.max_tokens,
            "chat_template_kwargs": {"enable_thinking": ctx.thinking},
        }
        body.update(pick_sampling(ctx.sampling, self.sampling_keys))
        if ctx.thinking:
            if ctx.thinking_effort:
                body["reasoning_effort"] = ctx.thinking_effort
        elif ctx.thinking_off == "effort_none":
            body["reasoning_effort"] = "none"
        return Request(
            url=endpoint(ctx.base_url, "/chat/completions"),
            headers=headers(Authorization=f"Bearer {ctx.api_key}"),
            body=body,
        )

    def events(self, resp, check_cancel: Callable[[], None]) -> Iterator[tuple[str, object]]:
        for _name, chunk in iter_sse(resp, check_cancel):
            error = api_error(chunk)
            if error is not None:
                raise error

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

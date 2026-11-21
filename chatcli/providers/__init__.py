# -*- coding: utf-8 -*-
"""协议适配器注册表。

每个适配器只做三件事：`build(ctx)` 产出完整请求、`events(resp, check_cancel)` 把流
归一成 `(kind, value)`、`sampling_keys` 声明它能发哪些采样键。选择哪个由当前 preset
的 `provider` 字段决定（见 chatcli/presets.py），会话内切换 preset 就可能换协议。
"""

from __future__ import annotations

from .anthropic import AnthropicAdapter
from .base import Context, Request, iter_sse
from .gemini import GeminiAdapter, InteractionsAdapter
from .openai import OpenAIAdapter

_ADAPTERS = {
    adapter.name: adapter
    for adapter in (
        OpenAIAdapter(),
        AnthropicAdapter(),
        GeminiAdapter(),
        InteractionsAdapter(),
    )
}

NAMES: tuple[str, ...] = tuple(_ADAPTERS)


def get(name: str):
    """按名字取适配器；未知名字报出可用列表而不是 KeyError。"""
    try:
        return _ADAPTERS[name]
    except KeyError:
        raise RuntimeError(
            f"未知的 provider {name!r}，可用：{' / '.join(NAMES)}"
        ) from None


def sampling_keys(name: str) -> frozenset[str]:
    """该协议实际会发送的采样键（未知名字返回空集，/params 只显示一行）。"""
    adapter = _ADAPTERS.get(name)
    return adapter.sampling_keys if adapter else frozenset()


__all__ = [
    "Context",
    "Request",
    "NAMES",
    "get",
    "iter_sse",
    "sampling_keys",
]

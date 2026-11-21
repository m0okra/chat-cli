# -*- coding: utf-8 -*-
"""流式对话的门面：组装请求上下文、发流式请求、把事件交给适配器解析。

`stream_chat` 必须通过 `api.stream_chat(...)` 调用（不要 `from .api import
stream_chat`），否则测试替换 `api.stream_chat` 会静默失效。

协议本身在 `chatcli/providers/`：本模块只管"取当前生效的配置 → 让适配器拼请求 →
用 requests 发出去 → 逐条产出适配器解析好的 (kind, text)"。取消信号也在这里，
把 `_check_cancel` 传给适配器，provider 就不用反向 import 本模块。
"""

from __future__ import annotations

import threading

import requests

from . import config, presets, providers
from .providers.base import Context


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


def active_provider():
    """当前 preset 的 `provider` 对应的适配器（非法值在这里报出可用列表）。"""
    return providers.get(presets.current().provider)


def build_context(messages: list[dict]) -> Context:
    """把当前生效的配置拍平成适配器只读的 Context。

    每轮重新取 `presets.current()`：preset 文件是唯一配置来源，改完文件不必重启。
    思考开关取运行时值（会话级），不是文件里的 `enabled`。
    """
    preset = presets.current()
    return Context(
        messages=messages,
        model=preset.model,
        base_url=preset.base_url,
        api_key=preset.api_key,
        max_tokens=preset.max_tokens,
        sampling=preset.sampling,
        thinking=presets.thinking(),
        thinking_budget=preset.thinking["budget"],
        thinking_level=preset.thinking["level"],
        thinking_effort=preset.thinking["effort"],
        thinking_off=preset.thinking["off"],
    )


def stream_chat(messages: list[dict]):
    """向服务端发起流式请求，逐块 yield (kind, text)。

    kind: "reasoning" | "content" | "usage" | "finish"
    """
    adapter = active_provider()
    request = adapter.build(build_context(messages))

    with requests.post(
        request.url,
        headers=request.headers,
        json=request.body,
        stream=True,
        timeout=config.REQUEST_TIMEOUT,
    ) as resp:
        if resp.status_code >= 400:
            body = resp.text[:2000]
            raise RuntimeError(f"HTTP {resp.status_code}: {body}")

        yield from adapter.events(resp, _check_cancel)

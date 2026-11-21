# -*- coding: utf-8 -*-
"""协议适配器的公共部分：请求上下文、消息规整、SSE 迭代。

适配器只消费 `Context`，不读 `config` / `sampling` 的全局状态：`api.py` 把当前生效的
模型、密钥、采样参数和思考常量装进 Context 再交给它。这样离线测试喂一个对象就能
跑完，也避免 providers 反向依赖 api。

`iter_sse` 的取消检查由调用方传入（`api._check_cancel`），同理是为了不反向 import api。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Callable, Iterator

# llama.cpp 方言那一套键（OpenAI 适配器原样透传）。`presets.ALL_SAMPLING_KEYS` 取了
# 三个协议键集合的并集，所以能写进 preset 的键与适配器认识的键不会漂移。
LLAMA_CPP_SAMPLING_KEYS = frozenset({
    "temperature", "top_p", "top_k", "min_p", "typical_p", "presence_penalty",
    "frequency_penalty", "repeat_penalty", "repeat_last_n", "seed",
    "dry_multiplier", "dry_base", "dry_allowed_length", "dry_penalty_last_n",
    "xtc_probability", "xtc_threshold",
})
ANTHROPIC_SAMPLING_KEYS = frozenset({"temperature", "top_p", "top_k"})
GOOGLE_SAMPLING_KEYS = frozenset({
    "temperature", "top_p", "top_k", "presence_penalty", "frequency_penalty", "seed",
})

# 内部键 → Gemini / Interactions 的原生字段名
GOOGLE_SAMPLING_NAMES = {
    "top_p": "topP",
    "top_k": "topK",
    "presence_penalty": "presencePenalty",
    "frequency_penalty": "frequencyPenalty",
}


@dataclass(frozen=True)
class Context:
    """一次请求需要的全部外部状态（由 api.py 组装，适配器只读）。"""

    messages: list[dict]
    model: str
    base_url: str
    api_key: str
    max_tokens: int
    sampling: dict[str, float]
    thinking: bool
    thinking_budget: int
    thinking_level: str
    thinking_effort: str | None
    # 关思考时的方言："omit"（不发任何思考参数）/ "effort_none"（发 reasoning_effort:"none"）
    # / "unsupported"（上游强制思考，什么都不发）。真实取值来自 preset 的 thinking.off，
    # 适配器不自己推断；这里的缺省值只是给手工构造 Context 用的，与
    # presets.DEFAULT_THINKING_OFF 保持一致（adapters 不 import presets，所以字面量重了一份，
    # test_providers 有一条对得上号的一致性测试）。
    thinking_off: str = "effort_none"


@dataclass(frozen=True)
class Request:
    """适配器产出的完整 HTTP 请求。"""

    url: str
    headers: dict
    body: dict


# ---------------------------------------------------------------- 小工具


def endpoint(base_url: str, path: str) -> str:
    """BASE_URL 原样使用，只去掉尾部多余的 `/`，再拼版本段之后的路径。"""
    return base_url.rstrip("/") + path


def headers(**extra: str) -> dict:
    merged = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    merged.update(extra)
    return merged


def split_system(messages: list[dict]) -> tuple[str, list[dict]]:
    """拆出系统提示词，其余消息保留 role/content（content 统一成字符串）。"""
    system_parts: list[str] = []
    rest: list[dict] = []
    for message in messages:
        role = message.get("role")
        content = str(message.get("content") or "")
        if role == "system":
            system_parts.append(content)
        else:
            rest.append({"role": role, "content": content})
    return "\n\n".join(part for part in system_parts if part), rest


def merge_same_role(messages: list[dict]) -> list[dict]:
    """把连续同角色消息合并成一条（`\\n\\n` 连接）。

    `Session.context_messages()` 会跳过中断轮，于是可能出现连续 user：
    user1 / assistant1(中断，跳过) / user2。OpenAI 容忍这种序列，Anthropic 会自行合并，
    Gemini 则可能因为不交替而报错。
    """
    merged: list[dict] = []
    for message in messages:
        content = message.get("content") or ""
        if not content:
            continue
        role = message.get("role")
        if merged and merged[-1]["role"] == role:
            merged[-1]["content"] += "\n\n" + content
        else:
            merged.append({"role": role, "content": content})
    return merged


def pick_sampling(params: dict[str, float], allowed: frozenset[str]) -> dict[str, float]:
    """只留适配器认识的键，其余静默丢弃。"""
    return {
        key: value for key, value in params.items()
        if key in allowed and value is not None
    }


def google_sampling(params: dict[str, float]) -> dict:
    """内部键 → Gemini 驼峰字段；topK / seed 必须是整数。"""
    out: dict[str, float | int] = {}
    for key, value in pick_sampling(params, GOOGLE_SAMPLING_KEYS).items():
        if key in {"top_k", "seed"}:
            out[GOOGLE_SAMPLING_NAMES.get(key, key)] = int(value)
        else:
            out[GOOGLE_SAMPLING_NAMES.get(key, key)] = value
    return out


def api_error(payload: dict) -> RuntimeError | None:
    """把各家统一的 `{"error": {...}}` 折成异常对象；没有就返回 None。

    有的代理会在超时时发一条没有 `type`/`event` 的 `{"error": ...}` 帧，所以适配器
    要看负载里的 `error`，而不只是事件类型。
    """
    error = payload.get("error")
    if not isinstance(error, dict):
        return None
    code = error.get("code") or error.get("status") or error.get("type") or "?"
    message = error.get("message") or error
    return RuntimeError(f"服务端错误 {code}: {message}")


def iter_sse(resp, check_cancel: Callable[[], None]) -> Iterator[tuple[str | None, dict]]:
    """逐条产出 (SSE 事件名, JSON 负载)。

    只认 `data:` 行（Anthropic/Interactions 的 `event:` 行记下来配给下一条 data）；
    心跳/注释行、空行、非 JSON 一律跳过；`[DONE]` 结束。每行前查一次取消信号。
    """
    event_name: str | None = None
    for raw in resp.iter_lines(decode_unicode=False):
        check_cancel()
        if not raw:
            continue
        line = raw.decode("utf-8", errors="replace").strip()
        if not line or line.startswith(":"):
            continue
        if line.startswith("event:"):
            event_name = line[6:].strip()
            continue
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            break
        try:
            payload = json.loads(data)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        name, event_name = event_name, None
        yield name, payload

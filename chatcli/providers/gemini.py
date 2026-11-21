# -*- coding: utf-8 -*-
"""Google 两个适配器：generateContent 与 Interactions。

两者共用 key 头和采样参数的挑选，但请求体与事件流是两套：

- `gemini`：`POST /models/{model}:streamGenerateContent?alt=sse`，`contents` +
  `systemInstruction` + `generationConfig`，流里每个 chunk 是完整的
  GenerateContentResponse。
- `gemini-interactions`：`POST /interactions`，`input` 是步骤数组，服务端默认
  `store:true`，本程序固定 `store:false`（会话树在本地，服务端状态会让分支对不上）。

Interactions 的事件名在不同版本的文档里有 `step.*` / `content.*`、
`interaction.completed` / `interaction.complete` 两套写法，这里两套都认。
"""

from __future__ import annotations

from typing import Callable, Iterator

from .base import (
    GOOGLE_SAMPLING_KEYS,
    Context,
    Request,
    api_error,
    endpoint,
    google_sampling,
    headers,
    iter_sse,
    merge_same_role,
    pick_sampling,
    split_system,
)


def _count(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


class GeminiAdapter:
    name = "gemini"
    sampling_keys = GOOGLE_SAMPLING_KEYS

    def build(self, ctx: Context) -> Request:
        system, rest = split_system(ctx.messages)
        contents = [
            {
                "role": "model" if message["role"] == "assistant" else "user",
                "parts": [{"text": message["content"]}],
            }
            for message in merge_same_role(rest)
        ]

        generation: dict = google_sampling(ctx.sampling)
        generation["maxOutputTokens"] = ctx.max_tokens
        if ctx.thinking:
            generation["thinkingConfig"] = {
                "includeThoughts": True,
                "thinkingLevel": ctx.thinking_level,
            }

        body: dict = {"contents": contents, "generationConfig": generation}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}

        return Request(
            url=endpoint(
                ctx.base_url,
                f"/models/{ctx.model}:streamGenerateContent?alt=sse",
            ),
            headers=headers(**{"x-goog-api-key": ctx.api_key}),
            body=body,
        )

    def events(self, resp, check_cancel: Callable[[], None]) -> Iterator[tuple[str, object]]:
        usage: dict = {}
        for _name, chunk in iter_sse(resp, check_cancel):
            error = api_error(chunk)
            if error is not None:
                raise error

            for candidate in chunk.get("candidates") or []:
                content = candidate.get("content") or {}
                for part in content.get("parts") or []:
                    text = part.get("text")
                    if not text:
                        continue
                    if part.get("thought"):
                        yield "reasoning", text
                    else:
                        yield "content", text
                reason = candidate.get("finishReason")
                if reason:
                    yield "finish", reason

            meta = chunk.get("usageMetadata") or {}
            if meta:
                prompt = _count(meta.get("promptTokenCount"))
                completion = _count(meta.get("candidatesTokenCount"))
                usage = {
                    "prompt_tokens": prompt,
                    "completion_tokens": completion,
                    "total_tokens": _count(meta.get("totalTokenCount")) or prompt + completion,
                }
                thoughts = _count(meta.get("thoughtsTokenCount"))
                if thoughts:
                    usage["reasoning_tokens"] = thoughts

        if usage:
            yield "usage", usage


class InteractionsAdapter:
    name = "gemini-interactions"
    sampling_keys = GOOGLE_SAMPLING_KEYS

    def build(self, ctx: Context) -> Request:
        system, rest = split_system(ctx.messages)
        steps = [
            {
                "type": "user_input" if message["role"] == "user" else "model_output",
                "content": [{"type": "text", "text": message["content"]}],
            }
            for message in merge_same_role(rest)
        ]

        generation: dict = {
            key: int(value) if key in {"top_k", "seed"} else value
            for key, value in pick_sampling(ctx.sampling, self.sampling_keys).items()
        }
        generation["max_output_tokens"] = ctx.max_tokens
        if ctx.thinking:
            generation["thinking_level"] = str(ctx.thinking_level).lower()

        body: dict = {
            "model": ctx.model,
            "input": steps,
            "generation_config": generation,
            "store": False,
            "stream": True,
        }
        if system:
            body["system_instruction"] = system

        return Request(
            url=endpoint(ctx.base_url, "/interactions"),
            headers=headers(**{"x-goog-api-key": ctx.api_key}),
            body=body,
        )

    def events(self, resp, check_cancel: Callable[[], None]) -> Iterator[tuple[str, object]]:
        usage: dict = {}
        for name, payload in iter_sse(resp, check_cancel):
            kind = payload.get("event_type") or name or ""
            error = api_error(payload)
            if error is not None:
                raise error
            if kind == "error":
                raise RuntimeError(f"服务端错误: {payload}")

            if kind in {"step.delta", "content.delta"}:
                event = _delta_event(payload.get("delta") or {})
                if event:
                    yield event
                continue

            if kind in {"interaction.completed", "interaction.complete"}:
                interaction = payload.get("interaction") or {}
                status = interaction.get("status")
                if status:
                    yield "finish", status
                raw = interaction.get("usage")
                if isinstance(raw, dict) and raw:
                    usage = _interaction_usage(raw)
                continue

        if usage:
            yield "usage", usage


def _delta_event(delta: dict) -> tuple[str, str] | None:
    """把 Interactions 的增量统一成 (reasoning|content, 文本)。

    两套写法都认：`{"type":"text","text":"..."}` 与
    `{"type":"thought_summary","content":{"type":"text","text":"..."}}`。
    """
    if not isinstance(delta, dict):
        return None

    nested = delta.get("content")
    nested = nested if isinstance(nested, dict) else {}
    kind = delta.get("type") or nested.get("type")
    text = delta.get("text") or nested.get("text") or ""

    if kind in {"thought", "thinking", "thought_summary"} or delta.get("thought") or delta.get("thinking"):
        text = delta.get("thought") or delta.get("thinking") or text
        return ("reasoning", text) if text else None
    if kind == "text" or nested.get("type") == "text":
        return ("content", text) if text else None
    return None


def _interaction_usage(raw: dict) -> dict:
    prompt = _count(raw.get("total_input_tokens") or raw.get("input_tokens"))
    completion = _count(raw.get("total_output_tokens") or raw.get("output_tokens"))
    usage = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": _count(raw.get("total_tokens")) or prompt + completion,
    }
    thoughts = _count(raw.get("total_thought_tokens"))
    if thoughts:
        usage["reasoning_tokens"] = thoughts
    return usage

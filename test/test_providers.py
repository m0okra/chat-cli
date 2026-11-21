# -*- coding: utf-8 -*-
"""协议适配器的离线测试：不发网络请求，只喂构造好的 SSE 行。

适配器是 `Context -> Request` 的纯函数；事件解析只吃一个带 `iter_lines()` 的假响应。
`api.stream_chat` 的分发单独用 mock 掉 `requests.post` 验证。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from chatcli import api, config, presets, providers  # noqa: E402
from chatcli.providers import base  # noqa: E402

MESSAGES = [
    {"role": "system", "content": "SYS"},
    {"role": "user", "content": "你好"},
]
SAMPLING = {
    "temperature": 1.0,
    "top_p": 0.95,
    "top_k": 20,
    "min_p": 0.0,
    "presence_penalty": 1.5,
    "repeat_penalty": 1.0,
}


def make_context(**overrides) -> base.Context:
    values = dict(
        messages=list(MESSAGES),
        model="test-model",
        base_url="https://gw.example/v1/",
        api_key="KEY",
        max_tokens=8192,
        sampling=dict(SAMPLING),
        thinking=True,
        thinking_budget=4096,
        thinking_level="MEDIUM",
        thinking_effort=None,
        thinking_off="omit",
    )
    values.update(overrides)
    return base.Context(**values)


class FakeResponse:
    """够 iter_sse 用：iter_lines 返回 bytes，另带状态码与错误体。"""

    def __init__(self, lines: list[str], status_code: int = 200, text: str = ""):
        self._lines = [line.encode("utf-8") for line in lines]
        self.status_code = status_code
        self.text = text

    def iter_lines(self, decode_unicode: bool = False):
        return iter(self._lines)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def collect(adapter, lines: list[str]) -> list[tuple[str, object]]:
    return list(adapter.events(FakeResponse(lines), lambda: None))


# ---------------------------------------------------------------- openai


class OpenAITests(unittest.TestCase):
    def test_request_is_unchanged(self) -> None:
        adapter = providers.get("openai")
        request = adapter.build(make_context(thinking_effort="high"))

        self.assertEqual(request.url, "https://gw.example/v1/chat/completions")
        self.assertEqual(request.headers["Authorization"], "Bearer KEY")
        body = request.body
        self.assertEqual(body["model"], "test-model")
        self.assertEqual(body["messages"], MESSAGES)
        self.assertTrue(body["stream"])
        self.assertEqual(body["max_tokens"], 8192)
        self.assertTrue(body["chat_template_kwargs"]["enable_thinking"])
        self.assertEqual(body["reasoning_effort"], "high")
        # llama.cpp 方言的键原样透传
        self.assertEqual(body["repeat_penalty"], 1.0)
        self.assertEqual(body["temperature"], 1.0)

    def test_reasoning_effort_needs_thinking_on(self) -> None:
        """它是一些网关（MiniMax 系）真正的思考触发器，关掉思考时不能再带。"""
        adapter = providers.get("openai")
        off = adapter.build(make_context(thinking=False, thinking_effort="high")).body
        self.assertNotIn("reasoning_effort", off)
        self.assertFalse(off["chat_template_kwargs"]["enable_thinking"])
        on = adapter.build(make_context(thinking=True, thinking_effort="high")).body
        self.assertEqual(on["reasoning_effort"], "high")

    def test_thinking_off_style_selects_the_wire_shape(self) -> None:
        """关思考的方言由 preset 决定：DeepSeek 要显式 none，llama.cpp 用 omit，
        强制思考的上游用 unsupported（不发参数）。"""
        adapter = providers.get("openai")
        omitted = adapter.build(make_context(thinking=False, thinking_off="omit")).body
        self.assertNotIn("reasoning_effort", omitted)
        explicit = adapter.build(
            make_context(thinking=False, thinking_off="effort_none")
        ).body
        self.assertEqual(explicit["reasoning_effort"], "none")
        # 上游强制思考：不发任何思考参数（真 API 对 none/disabled 会 400）
        locked = adapter.build(make_context(thinking=False, thinking_off="unsupported")).body
        self.assertNotIn("reasoning_effort", locked)
        # 开着时不受 off 影响
        on = adapter.build(
            make_context(thinking=True, thinking_effort="high", thinking_off="effort_none")
        ).body
        self.assertEqual(on["reasoning_effort"], "high")

    def test_context_defaults_match_the_preset_default(self) -> None:
        """Context 是手工构造时的兜底，必须与 preset 的缺省方言一致。"""
        default = base.Context.__dataclass_fields__["thinking_off"].default
        self.assertEqual(default, presets.DEFAULT_THINKING_OFF)

    def test_events(self) -> None:
        lines = [
            'data: {"choices":[{"delta":{"reasoning_content":"想"},"finish_reason":null}]}',
            'data: {"choices":[{"delta":{"content":"答"},"finish_reason":"stop"}]}',
            'data: {"choices":[],"usage":{"prompt_tokens":1,"completion_tokens":2,"total_tokens":3}}',
            "data: [DONE]",
        ]
        self.assertEqual(
            collect(providers.get("openai"), lines),
            [
                ("reasoning", "想"),
                ("content", "答"),
                ("finish", "stop"),
                ("usage", {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}),
            ],
        )

    def test_error_event(self) -> None:
        with self.assertRaises(RuntimeError) as caught:
            collect(providers.get("openai"), [
                'data: {"error":{"code":"x","message":"boom"}}',
            ])
        self.assertIn("boom", str(caught.exception))


# ---------------------------------------------------------------- anthropic


class AnthropicTests(unittest.TestCase):
    def test_request_lifts_system_and_sends_thinking_budget(self) -> None:
        request = providers.get("anthropic").build(make_context())

        self.assertEqual(request.url, "https://gw.example/v1/messages")
        self.assertEqual(request.headers["x-api-key"], "KEY")
        self.assertEqual(request.headers["anthropic-version"], "2023-06-01")
        body = request.body
        self.assertEqual(body["system"], "SYS")
        self.assertEqual(body["messages"], [
            {"role": "user", "content": [{"type": "text", "text": "你好"}]},
        ])
        self.assertEqual(body["max_tokens"], 8192)
        self.assertEqual(body["thinking"], {"type": "enabled", "budget_tokens": 4096})
        # 思考开启时协议不接受这三个采样参数
        for key in ("temperature", "top_p", "top_k", "min_p", "repeat_penalty"):
            self.assertNotIn(key, body)

    def test_request_without_thinking_keeps_supported_sampling(self) -> None:
        body = providers.get("anthropic").build(make_context(thinking=False)).body

        self.assertNotIn("thinking", body)
        self.assertEqual(body["temperature"], 1.0)
        self.assertEqual(body["top_p"], 0.95)
        self.assertEqual(body["top_k"], 20)
        self.assertNotIn("min_p", body)
        self.assertNotIn("repeat_penalty", body)

    def test_consecutive_same_role_is_merged(self) -> None:
        body = providers.get("anthropic").build(make_context(
            messages=[
                {"role": "system", "content": "SYS"},
                {"role": "user", "content": "第一问"},
                {"role": "user", "content": "第二问"},
            ],
            thinking=False,
        )).body
        self.assertEqual(body["messages"], [
            {"role": "user", "content": [{"type": "text", "text": "第一问\n\n第二问"}]},
        ])

    def test_events(self) -> None:
        lines = [
            "event: message_start",
            'data: {"type":"message_start","message":{"usage":{"input_tokens":10,"output_tokens":1}}}',
            "event: content_block_delta",
            'data: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"想"}}',
            "event: content_block_delta",
            'data: {"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"答"}}',
            "event: message_delta",
            'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":7}}',
            "event: message_stop",
            'data: {"type":"message_stop"}',
        ]
        self.assertEqual(
            collect(providers.get("anthropic"), lines),
            [
                ("reasoning", "想"),
                ("content", "答"),
                ("finish", "end_turn"),
                ("usage", {"prompt_tokens": 10, "completion_tokens": 7, "total_tokens": 17}),
            ],
        )

    def test_error_event(self) -> None:
        with self.assertRaises(RuntimeError) as caught:
            collect(providers.get("anthropic"), [
                "event: error",
                'data: {"type":"error","error":{"type":"overloaded_error","message":"overloaded"}}',
            ])
        self.assertIn("overloaded", str(caught.exception))

    def test_unnamed_error_frame(self) -> None:
        # 代理超时时会发没有 event/type 的裸 error 帧，不能静默吞掉
        with self.assertRaises(RuntimeError) as caught:
            collect(providers.get("anthropic"), [
                'data: {"error":{"message":"stream timeout"}}',
            ])
        self.assertIn("stream timeout", str(caught.exception))


# ---------------------------------------------------------------- gemini


class GeminiTests(unittest.TestCase):
    def test_request(self) -> None:
        request = providers.get("gemini").build(make_context())

        self.assertEqual(
            request.url,
            "https://gw.example/v1/models/test-model:streamGenerateContent?alt=sse",
        )
        self.assertEqual(request.headers["x-goog-api-key"], "KEY")
        body = request.body
        self.assertEqual(body["systemInstruction"], {"parts": [{"text": "SYS"}]})
        self.assertEqual(body["contents"], [
            {"role": "user", "parts": [{"text": "你好"}]},
        ])
        generation = body["generationConfig"]
        self.assertEqual(generation["maxOutputTokens"], 8192)
        self.assertEqual(generation["temperature"], 1.0)
        self.assertEqual(generation["topP"], 0.95)
        self.assertEqual(generation["topK"], 20)
        self.assertEqual(generation["presencePenalty"], 1.5)
        self.assertEqual(
            generation["thinkingConfig"],
            {"includeThoughts": True, "thinkingLevel": "MEDIUM"},
        )
        for key in ("min_p", "repeat_penalty", "repeatPenalty"):
            self.assertNotIn(key, generation)

    def test_request_without_thinking_omits_thinking_config(self) -> None:
        generation = providers.get("gemini").build(
            make_context(thinking=False)
        ).body["generationConfig"]
        self.assertNotIn("thinkingConfig", generation)

    def test_events(self) -> None:
        lines = [
            'data: {"candidates":[{"content":{"parts":[{"text":"想","thought":true}]}}]}',
            'data: {"candidates":[{"content":{"parts":[{"text":"答"}]},"finishReason":"STOP"}]}',
            'data: {"candidates":[],"usageMetadata":{"promptTokenCount":3,'
            '"candidatesTokenCount":4,"totalTokenCount":7,"thoughtsTokenCount":2}}',
        ]
        self.assertEqual(
            collect(providers.get("gemini"), lines),
            [
                ("reasoning", "想"),
                ("content", "答"),
                ("finish", "STOP"),
                ("usage", {
                    "prompt_tokens": 3,
                    "completion_tokens": 4,
                    "total_tokens": 7,
                    "reasoning_tokens": 2,
                }),
            ],
        )

    def test_error_payload(self) -> None:
        with self.assertRaises(RuntimeError) as caught:
            collect(providers.get("gemini"), [
                'data: {"error":{"code":400,"message":"bad request"}}',
            ])
        self.assertIn("bad request", str(caught.exception))


# ---------------------------------------------------------------- interactions


class InteractionsTests(unittest.TestCase):
    def test_request_is_stateless(self) -> None:
        request = providers.get("gemini-interactions").build(make_context())

        self.assertEqual(request.url, "https://gw.example/v1/interactions")
        self.assertEqual(request.headers["x-goog-api-key"], "KEY")
        body = request.body
        self.assertEqual(body["model"], "test-model")
        self.assertFalse(body["store"])
        self.assertTrue(body["stream"])
        self.assertEqual(body["system_instruction"], "SYS")
        self.assertEqual(body["input"], [
            {"type": "user_input", "content": [{"type": "text", "text": "你好"}]},
        ])
        generation = body["generation_config"]
        self.assertEqual(generation["max_output_tokens"], 8192)
        self.assertEqual(generation["thinking_level"], "medium")
        self.assertEqual(generation["top_k"], 20)
        self.assertEqual(generation["presence_penalty"], 1.5)
        self.assertNotIn("min_p", generation)

    def test_step_events(self) -> None:
        lines = [
            "event: step.start",
            'data: {"event_type":"step.start","index":0,"step":{"type":"model_output"}}',
            "event: step.delta",
            'data: {"event_type":"step.delta","index":0,"delta":{"type":"thought","thought":"想"}}',
            "event: step.delta",
            'data: {"event_type":"step.delta","index":1,"delta":{"type":"text","text":"答"}}',
            "event: step.stop",
            'data: {"event_type":"step.stop","index":1}',
            "event: interaction.completed",
            'data: {"event_type":"interaction.completed","interaction":{"status":"completed",'
            '"usage":{"total_input_tokens":11,"total_output_tokens":90,'
            '"total_tokens":346,"total_thought_tokens":245}}}',
            "event: done",
            "data: [DONE]",
        ]
        self.assertEqual(
            collect(providers.get("gemini-interactions"), lines),
            [
                ("reasoning", "想"),
                ("content", "答"),
                ("finish", "completed"),
                ("usage", {
                    "prompt_tokens": 11,
                    "completion_tokens": 90,
                    "total_tokens": 346,
                    "reasoning_tokens": 245,
                }),
            ],
        )

    def test_content_delta_aliases(self) -> None:
        lines = [
            "event: content.delta",
            'data: {"event_type":"content.delta","index":0,'
            '"delta":{"type":"thought_summary","content":{"type":"text","text":"想"}}}',
            "event: content.delta",
            'data: {"event_type":"content.delta","index":0,'
            '"delta":{"type":"text","text":"答"}}',
            "event: interaction.complete",
            'data: {"event_type":"interaction.complete","interaction":{"status":"completed"}}',
        ]
        self.assertEqual(
            collect(providers.get("gemini-interactions"), lines),
            [("reasoning", "想"), ("content", "答"), ("finish", "completed")],
        )

    def test_error_event(self) -> None:
        with self.assertRaises(RuntimeError) as caught:
            collect(providers.get("gemini-interactions"), [
                "event: error",
                'data: {"event_type":"error","error":{"message":"nope","code":"invalid_request"}}',
            ])
        self.assertIn("nope", str(caught.exception))


# ---------------------------------------------------------------- 门面与注册表


class ApiFacadeTests(unittest.TestCase):
    """门面从当前 preset 取配置（没有环境变量、没有硬编码）。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._presets_dir = config.PRESETS_DIR
        self.addCleanup(setattr, config, "PRESETS_DIR", self._presets_dir)
        self.addCleanup(presets.reset_state)
        config.PRESETS_DIR = Path(self._tmp.name)
        presets.reset_state()

    def _activate(self, provider: str) -> None:
        payload = {
            "api_key": "KEY",
            "base_url": "https://gw.example/v1",
            "provider": provider,
            "model": "test-model",
        }
        path = config.PRESETS_DIR / "test.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        presets.activate("test.json")

    def test_dispatch_uses_selected_provider(self) -> None:
        self._activate("anthropic")
        response = FakeResponse([
            'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}',
        ])
        with mock.patch("chatcli.api.requests.post", return_value=response) as post:
            events = list(api.stream_chat(MESSAGES))

        self.assertEqual(events, [("finish", "end_turn")])
        url = post.call_args.args[0]
        self.assertEqual(url, "https://gw.example/v1/messages")
        headers = post.call_args.kwargs["headers"]
        self.assertEqual(headers["x-api-key"], "KEY")
        self.assertNotIn("Authorization", headers)

    def test_http_error_bubbles_up(self) -> None:
        self._activate("openai")
        with mock.patch(
            "chatcli.api.requests.post",
            return_value=FakeResponse([], status_code=400, text="bad key"),
        ):
            with self.assertRaises(RuntimeError) as caught:
                list(api.stream_chat(MESSAGES))
        self.assertIn("HTTP 400", str(caught.exception))
        self.assertIn("bad key", str(caught.exception))

    def test_unknown_provider_lists_choices(self) -> None:
        path = config.PRESETS_DIR / "bad.json"
        path.write_text(
            json.dumps({"api_key": "", "base_url": "", "provider": "nope"}),
            encoding="utf-8",
        )
        with self.assertRaises(presets.PresetError) as caught:
            presets.activate("bad.json")
        self.assertIn("openai", str(caught.exception))
        self.assertIn("gemini-interactions", str(caught.exception))

    def test_context_comes_from_the_preset(self) -> None:
        self._activate("openai")
        presets.set_thinking(False)
        ctx = api.build_context(MESSAGES)
        self.assertEqual(ctx.model, "test-model")
        self.assertEqual(ctx.base_url, "https://gw.example/v1")
        self.assertEqual(ctx.api_key, "KEY")
        self.assertEqual(ctx.max_tokens, config.DEFAULT_MAX_TOKENS)
        self.assertFalse(ctx.thinking)
        self.assertEqual(ctx.thinking_budget, config.DEFAULT_THINKING_BUDGET)
        self.assertEqual(ctx.thinking_level, config.DEFAULT_THINKING_LEVEL)


class RegistryTests(unittest.TestCase):
    def test_names(self) -> None:
        self.assertEqual(
            providers.NAMES,
            ("openai", "anthropic", "gemini", "gemini-interactions"),
        )

    def test_sampling_keys_match_preset_validation(self) -> None:
        self.assertEqual(set(providers.sampling_keys("openai")), presets.ALL_SAMPLING_KEYS)
        self.assertEqual(
            providers.sampling_keys("anthropic"),
            frozenset({"temperature", "top_p", "top_k"}),
        )
        self.assertEqual(providers.sampling_keys("nope"), frozenset())


class SseTests(unittest.TestCase):
    def test_comments_and_bad_json_are_skipped(self) -> None:
        out = list(base.iter_sse(
            FakeResponse([
                ": keep-alive",
                "",
                "event: ping",
                "data: not-json",
                "data: {\"a\":1}",
                "data: [DONE]",
                "data: {\"b\":2}",
            ]),
            lambda: None,
        ))
        self.assertEqual(out, [("ping", {"a": 1})])


if __name__ == "__main__":
    unittest.main()

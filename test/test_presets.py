# -*- coding: utf-8 -*-
"""`chatcli/presets.py` 的离线测试：文件校验、文件名、运行时状态、轮换、落盘。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from chatcli import config, presets  # noqa: E402
from chatcli.sessions import Session, load_session  # noqa: E402


class PresetTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self._saved = (config.PRESETS_DIR, config.SESSIONS_DIR)
        self.addCleanup(self._restore)
        config.PRESETS_DIR = base / "presets"
        config.SESSIONS_DIR = base / "sessions"
        presets.reset_state()

    def _restore(self) -> None:
        config.PRESETS_DIR, config.SESSIONS_DIR = self._saved
        presets.reset_state()

    def write(self, name: str, payload: dict | str) -> Path:
        config.PRESETS_DIR.mkdir(parents=True, exist_ok=True)
        path = config.PRESETS_DIR / name
        text = payload if isinstance(payload, str) else json.dumps(payload)
        path.write_text(text, encoding="utf-8")
        return path

    def minimal(self, **extra) -> dict:
        payload = {"api_key": "", "base_url": ""}
        payload.update(extra)
        return payload


class SchemaTests(PresetTestBase):
    def test_minimal_file_falls_back_to_defaults(self) -> None:
        self.write("a.json", self.minimal())
        preset = presets.load("a.json")
        self.assertEqual(preset.provider, config.DEFAULT_PROVIDER)
        self.assertEqual(preset.model, config.DEFAULT_MODEL)
        self.assertEqual(preset.max_tokens, config.DEFAULT_MAX_TOKENS)
        self.assertTrue(preset.thinking["enabled"])
        self.assertEqual(preset.thinking["effort"], config.DEFAULT_THINKING_EFFORT)
        self.assertEqual(preset.thinking["off"], "effort_none")
        self.assertEqual(preset.thinking["budget"], config.DEFAULT_THINKING_BUDGET)
        self.assertEqual(preset.thinking["level"], config.DEFAULT_THINKING_LEVEL)
        self.assertEqual(preset.sampling, config.DEFAULT_SAMPLING)

    def test_empty_api_key_is_legal(self) -> None:
        self.write("local.json", {"api_key": "", "base_url": "http://localhost:8080/v1"})
        self.assertEqual(presets.load("local.json").api_key, "")

    def test_missing_api_key_is_an_error(self) -> None:
        self.write("bad.json", {"base_url": ""})
        with self.assertRaises(presets.PresetError) as caught:
            presets.load("bad.json")
        self.assertIn("缺少必填键 api_key", str(caught.exception))

    def test_unknown_top_level_key_is_an_error(self) -> None:
        self.write("bad.json", self.minimal(temprature=0.5))
        with self.assertRaises(presets.PresetError) as caught:
            presets.load("bad.json")
        self.assertIn("未知字段", str(caught.exception))

    def test_unknown_provider_lists_choices(self) -> None:
        self.write("bad.json", self.minimal(provider="openai2"))
        with self.assertRaises(presets.PresetError) as caught:
            presets.load("bad.json")
        self.assertIn("openai", str(caught.exception))
        self.assertIn("gemini-interactions", str(caught.exception))

    def test_non_object_top_level_is_an_error(self) -> None:
        self.write("bad.json", "[]")
        with self.assertRaises(presets.PresetError) as caught:
            presets.load("bad.json")
        self.assertIn("顶层必须是 JSON 对象", str(caught.exception))

    def test_json_syntax_error_reports_position(self) -> None:
        self.write("bad.json", '{\n  "api_key": ""\n  "base_url": ""\n}')
        with self.assertRaises(presets.PresetError) as caught:
            presets.load("bad.json")
        self.assertIn("JSON 语法错误", str(caught.exception))
        self.assertIn("第 3 行", str(caught.exception))

    def test_max_tokens_must_be_a_positive_integer(self) -> None:
        self.write("bad.json", self.minimal(max_tokens="8192"))
        with self.assertRaises(presets.PresetError):
            presets.load("bad.json")
        self.write("bad.json", self.minimal(max_tokens=0))
        with self.assertRaises(presets.PresetError) as caught:
            presets.load("bad.json")
        self.assertIn("≥ 1", str(caught.exception))

    def test_thinking_defaults_follow_provider(self) -> None:
        self.write("a.json", self.minimal(provider="anthropic"))
        preset = presets.load("a.json")
        self.assertEqual(preset.thinking["budget"], config.DEFAULT_THINKING_BUDGET)

    def test_thinking_key_of_another_provider_warns(self) -> None:
        self.write("a.json", self.minimal(provider="anthropic", thinking={"budget": 1000, "effort": "high"}))
        preset = presets.load("a.json")
        self.assertEqual(preset.thinking["budget"], 1000)
        self.assertTrue(any("thinking.effort" in w for w in preset.warnings))

    def test_thinking_typo_is_an_error(self) -> None:
        self.write("bad.json", self.minimal(thinking={"efort": "high"}))
        with self.assertRaises(presets.PresetError) as caught:
            presets.load("bad.json")
        self.assertIn("未知字段", str(caught.exception))

    def test_thinking_off_style_is_validated(self) -> None:
        self.write("bad.json", self.minimal(thinking={"off": "none"}))
        with self.assertRaises(presets.PresetError) as caught:
            presets.load("bad.json")
        self.assertIn("thinking.off", str(caught.exception))

        for style in ("effort_none", "omit", "unsupported"):
            self.write("ok.json", self.minimal(thinking={"off": style}))
            self.assertEqual(presets.load("ok.json").thinking["off"], style)

    def test_thinking_enabled_must_be_boolean(self) -> None:
        self.write("bad.json", self.minimal(thinking={"enabled": "yes"}))
        with self.assertRaises(presets.PresetError) as caught:
            presets.load("bad.json")
        self.assertIn("true/false", str(caught.exception))

    def test_sampling_falls_back_per_key(self) -> None:
        self.write("a.json", self.minimal(sampling={"temperature": 0.3}))
        preset = presets.load("a.json")
        self.assertEqual(preset.sampling["temperature"], 0.3)
        self.assertEqual(preset.sampling["top_p"], config.DEFAULT_SAMPLING["top_p"])

    def test_sampling_unknown_key_is_an_error(self) -> None:
        self.write("bad.json", self.minimal(sampling={"temperatur": 0.3}))
        with self.assertRaises(presets.PresetError) as caught:
            presets.load("bad.json")
        self.assertIn("未知采样参数", str(caught.exception))

    def test_sampling_key_dropped_by_provider_only_warns(self) -> None:
        self.write(
            "a.json",
            self.minimal(provider="anthropic", sampling={"min_p": 0.1}),
        )
        preset = presets.load("a.json")
        self.assertEqual(preset.sampling["min_p"], 0.1)
        self.assertTrue(any("min_p" in w for w in preset.warnings))

    def test_sampling_int_keys_must_be_whole(self) -> None:
        self.write("bad.json", self.minimal(sampling={"top_k": 20.5}))
        with self.assertRaises(presets.PresetError) as caught:
            presets.load("bad.json")
        self.assertIn("应为整数", str(caught.exception))


class NameTests(PresetTestBase):
    def test_bare_name_gets_extension_and_case_insensitive_lookup(self) -> None:
        self.write("DeepSeek.JSON", self.minimal())
        self.assertEqual(presets.find_path("deepseek").name, "DeepSeek.JSON")
        self.assertEqual(presets.find_path("DEEPSEEK.json").name, "DeepSeek.JSON")

    def test_paths_are_rejected(self) -> None:
        for bad in ("../x.json", "sub/x.json", r"sub\x.json", "C:x.json", "~/.x.json"):
            with self.assertRaises(presets.PresetError) as caught:
                presets.normalize_name(bad)
            self.assertIn("不能带路径", str(caught.exception))

    def test_missing_file_lists_available(self) -> None:
        self.write("a.json", self.minimal())
        with self.assertRaises(presets.PresetError) as caught:
            presets.find_path("nope")
        self.assertIn("a.json", str(caught.exception))

    def test_sorted_case_insensitive(self) -> None:
        for name in ("z.json", "B.json", "a.json"):
            self.write(name, self.minimal())
        self.assertEqual(presets.list_names(), ["a.json", "B.json", "z.json"])


class RuntimeTests(PresetTestBase):
    def test_activate_resets_thinking_from_file(self) -> None:
        self.write("on.json", self.minimal(thinking={"enabled": True, "effort": None}))
        self.write("off.json", self.minimal(thinking={"enabled": False, "effort": None}))
        presets.activate("on.json")
        self.assertTrue(presets.thinking())
        presets.set_thinking(False)
        presets.activate("off.json")
        self.assertFalse(presets.thinking())
        presets.activate("on.json")            # 切文件 = 整体替换
        self.assertTrue(presets.thinking())

    def test_rotate_wraps_and_skips_broken(self) -> None:
        self.write("a.json", self.minimal())
        self.write("b.json", self.minimal())
        self.write("c.json", "{")
        presets.activate("a.json")
        rotated, skipped = presets.rotate()
        self.assertEqual((rotated.name, skipped), ("b.json", 0))
        rotated, skipped = presets.rotate()
        self.assertEqual((rotated.name, skipped), ("a.json", 1))
        self.assertTrue(presets.is_dirty())

    def test_rotate_without_current_starts_at_first(self) -> None:
        self.write("a.json", self.minimal())
        self.write("b.json", self.minimal())
        rotated, _ = presets.rotate()
        self.assertEqual(rotated.name, "a.json")

    def test_popup_rows_include_invalid_files(self) -> None:
        self.write("a.json", self.minimal(model="mA"))
        self.write("b.json", "{")
        rows = presets.popup_rows()
        self.assertEqual([key for key, _text in rows], ["a.json", "b.json"])
        self.assertIn("mA", rows[0][1])
        self.assertIn("思考 开", rows[0][1])
        self.assertIn("[无效", rows[1][1])

    def test_popup_title_names_the_current_preset(self) -> None:
        self.write("a.json", self.minimal())
        presets.activate("a.json")
        self.assertIn("a.json", presets.popup_title())


class SessionStateTests(PresetTestBase):
    def make_session(self) -> Session:
        return Session.create("PROMPT", model_preset="a.json", thinking=True)

    def test_unsaved_session_rewrites_header(self) -> None:
        self.write("a.json", self.minimal())
        self.write("b.json", self.minimal())
        presets.activate("a.json")
        session = self.make_session()
        presets.activate("b.json")
        presets.set_thinking(False)
        presets.persist(session)
        self.assertEqual(session.header["model_preset"], "b.json")
        self.assertFalse(session.header["thinking"])

        session.append_message("user", "hi")
        reloaded = load_session(session.path)
        self.assertEqual(reloaded.model_preset, "b.json")
        self.assertFalse(reloaded.thinking)
        self.assertEqual(
            [e for e in reloaded.entries if e["type"] == "setting"], []
        )

    def test_saved_session_appends_setting(self) -> None:
        self.write("a.json", self.minimal())
        self.write("b.json", self.minimal())
        presets.activate("a.json")
        session = self.make_session()
        session.append_message("user", "hi")

        presets.activate("b.json")
        presets.set_thinking(False)
        self.assertTrue(presets.persist(session))
        self.assertFalse(presets.persist(session))   # 状态没变就不重复写

        reloaded = load_session(session.path)
        self.assertEqual(reloaded.model_preset, "b.json")
        self.assertFalse(reloaded.thinking)
        settings = [e for e in reloaded.entries if e["type"] == "setting"]
        self.assertEqual(len(settings), 1)
        self.assertEqual(settings[0]["id"], "2")   # 不得干扰消息 id 序列

    def test_persist_if_dirty_only_for_ctrl_p(self) -> None:
        self.write("a.json", self.minimal())
        self.write("b.json", self.minimal())
        presets.activate("a.json")
        session = self.make_session()
        session.append_message("user", "hi")
        self.assertFalse(presets.persist_if_dirty(session))
        presets.activate("b.json", dirty=True)
        self.assertTrue(presets.persist_if_dirty(session))
        self.assertFalse(presets.is_dirty())

    def test_use_for_session_prefers_recorded_thinking(self) -> None:
        self.write("a.json", self.minimal(thinking={"enabled": True, "effort": None}))
        presets.activate("a.json")
        session = self.make_session()
        session.append_message("user", "hi")
        presets.set_thinking(False)
        presets.persist(session)

        presets.reset_state()
        presets.use_for_session(session)
        self.assertFalse(presets.thinking())

    def test_use_for_session_falls_back_without_writing_back(self) -> None:
        self.write("a.json", self.minimal())
        self.write("b.json", self.minimal(model="fallback-model"))
        presets.activate("a.json")
        session = self.make_session()
        session.append_message("user", "hi")

        self.write("a.json", "{")
        presets.reset_state()
        preset = presets.use_for_session(session)
        self.assertEqual(preset.name, "b.json")
        self.assertEqual(session.model_preset, "a.json")   # 不写回


class TemplateTests(PresetTestBase):
    def test_default_payload_only_carries_openai_thinking(self) -> None:
        payload = presets.default_payload()
        self.assertEqual(payload["api_key"], "")
        self.assertEqual(payload["base_url"], "")
        self.assertEqual(
            payload["thinking"], {"enabled": True, "effort": "high"}
        )
        self.assertEqual(payload["sampling"], config.DEFAULT_SAMPLING)

    def test_write_default_creates_gitignore_and_keeps_existing(self) -> None:
        path = presets.write_default("default.json")
        self.assertTrue((config.PRESETS_DIR / ".gitignore").is_file())
        original = path.read_text(encoding="utf-8")
        self.assertEqual(presets.write_default("default.json").read_text(encoding="utf-8"), original)


if __name__ == "__main__":
    unittest.main()

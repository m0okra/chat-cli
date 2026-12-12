# -*- coding: utf-8 -*-
"""chatcli/prompts.py：名字解析、可用列表与浮窗行。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from chatcli import config, prompts  # noqa: E402


class PromptLibraryTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.default = base / "prompt.md"
        self.default.write_text("默认提示词", encoding="utf-8")
        self.prompts_dir = base / "prompts"
        self.prompts_dir.mkdir()
        self._saved = (config.PROMPTS_DIR, config.DEFAULT_PROMPT_FILE, config.SYSTEM_PROMPT_FILE)
        config.PROMPTS_DIR = self.prompts_dir
        config.DEFAULT_PROMPT_FILE = self.default
        config.SYSTEM_PROMPT_FILE = self.default

    def tearDown(self) -> None:
        config.PROMPTS_DIR, config.DEFAULT_PROMPT_FILE, config.SYSTEM_PROMPT_FILE = self._saved

    def write(self, name: str, text: str = "正文") -> Path:
        path = self.prompts_dir / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_files_are_sorted_and_include_the_default(self) -> None:
        self.write("Beta.md")
        self.write("alpha.md")
        self.write("notes.txt")
        self.assertEqual(
            prompts.list_names(), ["alpha.md", "Beta.md", "prompt.md"]
        )

    def test_default_is_dropped_when_prompts_dir_has_the_same_name(self) -> None:
        self.write("prompt.md", "目录里的那份")
        self.assertEqual(prompts.list_names(), ["prompt.md"])
        self.assertEqual(prompts.find_path("prompt").read_text(encoding="utf-8"), "目录里的那份")

    def test_missing_default_is_not_listed(self) -> None:
        self.default.unlink()
        self.write("alpha.md")
        self.assertEqual(prompts.list_names(), ["alpha.md"])

    def test_normalize_appends_extension_and_rejects_paths(self) -> None:
        self.assertEqual(prompts.normalize_name(" 安安 "), "安安.md")
        self.assertEqual(prompts.normalize_name("安安.MD"), "安安.MD")
        for bad in ("", "  ", "a/b.md", "a\\b.md", "C:b.md", ".", "..", ".md"):
            with self.assertRaises(prompts.PromptError):
                prompts.find_path(bad)

    def test_find_path_is_case_insensitive_and_lists_available(self) -> None:
        path = self.write("Alpha.md")
        self.assertEqual(prompts.find_path("alpha"), path)
        with self.assertRaises(prompts.PromptError) as caught:
            prompts.find_path("不存在")
        self.assertIn("Alpha.md", caught.exception.reason)

    def test_entries_mark_empty_files_invalid(self) -> None:
        self.write("good.md", "有内容")
        self.write("empty.md", "   \n")
        found = {item["name"]: item for item in prompts.entries()}
        self.assertTrue(found["good.md"]["valid"])
        self.assertEqual(found["good.md"]["chars"], len("有内容"))
        self.assertFalse(found["empty.md"]["valid"])
        self.assertIn("空的", found["empty.md"]["error"])

    def test_popup_rows_mark_the_current_file(self) -> None:
        self.write("other.md", "另一个")
        rows = dict(prompts.popup_rows())
        self.assertIn("（当前）", rows["prompt.md"])
        self.assertNotIn("（当前）", rows["other.md"])
        self.assertIn("当前 prompt.md", prompts.popup_title())

    def test_empty_directory_still_offers_the_default(self) -> None:
        self.assertEqual(prompts.list_names(), ["prompt.md"])
        self.assertEqual(prompts.find_path("prompt.md"), self.default)


if __name__ == "__main__":
    unittest.main()

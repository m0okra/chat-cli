# -*- coding: utf-8 -*-
"""转录区与整屏布局的"黄金画面"测试。

断言方式：把 `App` 跑在 `FakeTerminal` 上，直接比对还原出来的字符网格。只断言
"第 N 行含什么 / 总行数 / 光标行列"，不做逐像素快照 —— 改一个边框字符不会让全部
测试变红。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from chatcli.tui.app import App, NullDock, StatusInfo  # noqa: E402
from chatcli.tui.terminal import FakeTerminal  # noqa: E402
from chatcli.tui.text import visible_width  # noqa: E402
from chatcli.tui.transcript import BlockEntry, MessageEntry, NoticeEntry, Transcript  # noqa: E402


class TranscriptTests(unittest.TestCase):
    def test_message_renders_prefix(self) -> None:
        entry = MessageEntry("user")
        entry.append("你好")
        entry.finish()
        self.assertEqual(entry.render(40), ["你 > 你好"])

    def test_assistant_streaming_has_cursor(self) -> None:
        entry = MessageEntry("assistant")
        entry.append("答案")
        self.assertIn("▍", entry.render(40)[0])
        entry.finish()
        self.assertNotIn("▍", entry.render(40)[0])

    def test_reasoning_stays_dim_across_newlines(self) -> None:
        """回归：思考内容内部换行后，后面的行曾经会变回默认色。

        测试环境的 stdout 不是 tty，`console.colorize` 会返回纯文本，所以这里把
        colorize 强制成“一定带上颜色码”，否则这个用例根本看不到 SGR。
        """
        from unittest import mock

        from chatcli import console as console_module

        def always_color(text: str, color: str) -> str:
            return f"{color}{text}{console_module.RESET}"

        entry = MessageEntry("assistant")
        with mock.patch.object(console_module, "colorize", side_effect=always_color):
            entry.append("第一段思考\n第二段思考", reasoning=True)
            entry.append("答案")
            entry.finish()
            lines = entry.render(40)
        reasoning_lines = [line for line in lines if "段思考" in line]
        self.assertEqual(len(reasoning_lines), 2)
        for line in reasoning_lines:
            self.assertIn("\x1b[2m", line, line)

    def test_reasoning_precedes_answer(self) -> None:
        entry = MessageEntry("assistant")
        entry.append("想一下", reasoning=True)
        entry.append("答案")
        entry.finish()
        lines = entry.render(40)
        self.assertIn("[思考] 想一下", lines[0])
        self.assertEqual(lines[1], "")
        self.assertIn("[回答] 答案", lines[2])

    def test_block_wraps_by_display_width(self) -> None:
        entry = BlockEntry("中文中文中文")
        lines = entry.render(4)
        self.assertEqual(len(lines), 3)
        for line in lines:
            self.assertLessEqual(visible_width(line), 4)

    def test_notice_single_line(self) -> None:
        entry = NoticeEntry("[已导出] 3 条消息")
        self.assertEqual(len(entry.render(60)), 1)

    def test_transcript_rebuild_only_from_dirty_entry(self) -> None:
        transcript = Transcript()
        first = transcript.add(BlockEntry("a"))
        second = transcript.add(BlockEntry("b"))
        transcript.height(20)
        renders: list[str] = []
        first._render = lambda width: renders.append("first") or ["a"]  # type: ignore[method-assign]
        second._render = lambda width: renders.append("second") or ["b"]  # type: ignore[method-assign]
        second.invalidate()
        transcript.touch(second)
        transcript.height(20)
        self.assertEqual(renders, ["second"])

    def test_width_change_rewraps_everything(self) -> None:
        transcript = Transcript()
        transcript.add(BlockEntry("中文中文中文"))
        wide = transcript.height(20)
        narrow = transcript.height(4)
        self.assertEqual(wide, 1)
        self.assertEqual(narrow, 3)


class AppLayoutTests(unittest.TestCase):
    def make(self, width: int = 40, height: int = 12) -> tuple[App, FakeTerminal, Transcript, NullDock]:
        term = FakeTerminal(width, height)
        term.start()
        transcript = Transcript()
        dock = NullDock()
        app = App(term, transcript, dock)
        app.status = StatusInfo(left="模型", middle="上下文", right="↓")
        return app, term, transcript, dock

    def test_four_segments_are_placed(self) -> None:
        app, term, transcript, dock = self.make()
        transcript.add(BlockEntry("hello"))
        app.render_frame()
        lines = term.screen_lines()
        self.assertEqual(lines[0], "hello")
        self.assertIn("模型", lines[8])  # 状态行
        self.assertEqual(set(lines[9]), {"─"})  # 输入区上边框
        self.assertEqual(set(lines[11]), {"─"})  # 输入区下边框

    def test_cursor_sits_in_dock(self) -> None:
        app, term, transcript, dock = self.make()
        app.render_frame()
        row, _col = term.cursor_position()
        self.assertEqual(row, 10)  # 输入区正文那一行

    def test_follow_shows_tail_when_overflowing(self) -> None:
        app, term, transcript, _dock = self.make(height=8)
        # 8 行屏 → transcript 4 行
        for index in range(10):
            transcript.add(BlockEntry(f"line{index}"))
        app.render_frame()
        lines = [line.rstrip("│┃ ") for line in term.screen_lines()]
        self.assertEqual(lines[0], "line6")
        self.assertEqual(lines[3], "line9")

    def test_scroll_up_stops_following(self) -> None:
        app, term, transcript, _dock = self.make(height=8)
        for index in range(10):
            transcript.add(BlockEntry(f"line{index}"))
        app.render_frame()
        app.scroll_by(-2)
        app.render_frame()
        self.assertFalse(app.follow)
        lines = [line.rstrip("│┃ ") for line in term.screen_lines()]
        self.assertEqual(lines[0], "line4")

    def test_jump_label_and_scrollbar_appear_when_scrolled_away(self) -> None:
        app, term, transcript, _dock = self.make(height=8)
        for index in range(10):
            transcript.add(BlockEntry(f"line{index}"))
        app.render_frame()
        app.scroll_to_top()
        app.render_frame()
        lines = term.screen_lines()
        self.assertIn("Jump to latest", lines[3])  # 最后一条转录行
        self.assertEqual(lines[0][-1], "┃")  # 滚动条滑块在顶部

    def test_scroll_to_bottom_restores_follow(self) -> None:
        app, term, transcript, _dock = self.make(height=8)
        for index in range(10):
            transcript.add(BlockEntry(f"line{index}"))
        app.render_frame()
        app.scroll_to_top()
        app.render_frame()
        app.scroll_to_bottom()
        app.render_frame()
        self.assertTrue(app.follow)
        self.assertNotIn("Jump to latest", "\n".join(term.screen_lines()))

    def test_no_scrollbar_when_content_fits(self) -> None:
        app, term, transcript, _dock = self.make()
        transcript.add(BlockEntry("short"))
        app.render_frame()
        self.assertNotIn("┃", "\n".join(term.screen_lines()))
        self.assertNotIn("│", "\n".join(term.screen_lines()))

    def test_narrow_terminal_cjk_never_exceeds_width(self) -> None:
        app, term, transcript, _dock = self.make(width=13, height=8)
        entry = MessageEntry("user")
        entry.append("中文中文中文中文中文")
        entry.finish()
        transcript.add(entry)
        app.render_frame()
        for line in term.screen_lines():
            self.assertLessEqual(visible_width(line), 13, line)

    def test_flash_shows_in_status_right(self) -> None:
        app, term, transcript, _dock = self.make()
        app.flash("已复制 128 字")
        app.render_frame()
        self.assertIn("已复制 128 字", term.screen_lines()[8])

    def test_resize_rewraps(self) -> None:
        app, term, transcript, _dock = self.make(width=40, height=8)
        transcript.add(BlockEntry("中文中文中文中文中文中文"))
        app.render_frame()
        self.assertEqual(term.screen_lines()[0].count("中"), 6)
        self.assertEqual(len([line for line in term.screen_lines() if "中" in line]), 1)
        term.resize(12, 8)
        app.render_frame()
        self.assertLessEqual(visible_width(term.screen_lines()[0]), 12)
        self.assertGreater(len([line for line in term.screen_lines() if "中" in line]), 1)

    def test_jump_label_is_not_dimmed_by_background(self) -> None:
        """回归：跳转标记盖在 DIM 提示上时，标记行曾跟着变深色。"""
        app, term, transcript, _dock = self.make(height=8)
        app.status = StatusInfo(left="x")
        for index in range(6):
            transcript.add(NoticeEntry(f"[提示] 第 {index} 条"))
        app.render_frame()
        app.scroll_to_top()
        app.render_frame()
        target = 3  # 最后一条转录行
        raw = app.screen.lines[target]
        self.assertIn("Jump to latest", raw)
        head = raw.split("\x1b[7m")[0]
        self.assertTrue(head.endswith("\x1b[0m"), repr(head))

    def test_status_survives_narrow_width(self) -> None:
        app, term, _transcript, _dock = self.make(width=8, height=6)
        app.status = StatusInfo(left="模型名", middle="上下文很多", right="↓")
        app.render_frame()
        self.assertLessEqual(visible_width(term.screen_lines()[4]), 8)


if __name__ == "__main__":
    unittest.main()

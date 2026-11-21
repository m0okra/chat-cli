# -*- coding: utf-8 -*-
"""TUI 底层（宽度计算 / 假终端 / 屏幕差分）的单元测试。

这一层不碰键盘也不碰鼠标，所以可以全自动跑：给屏幕喂行、断言 FakeTerminal 还原出的
字符网格，等价于"用户看到的画面"。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from chatcli.tui import text as tui_text  # noqa: E402
from chatcli.tui.screen import Screen  # noqa: E402
from chatcli.tui.terminal import FakeTerminal  # noqa: E402


class WidthTests(unittest.TestCase):
    def test_ascii_and_cjk(self) -> None:
        self.assertEqual(tui_text.visible_width("abc"), 3)
        self.assertEqual(tui_text.visible_width("中文"), 4)
        self.assertEqual(tui_text.visible_width("a中b"), 4)

    def test_ansi_is_invisible(self) -> None:
        self.assertEqual(tui_text.visible_width("\x1b[31m红\x1b[0m"), 2)
        self.assertEqual(tui_text.visible_width("\x1b[1;38;5;208mabc\x1b[0m"), 3)

    def test_osc_and_apc_are_invisible(self) -> None:
        self.assertEqual(tui_text.visible_width("\x1b]8;;http://x\x07link\x1b]8;;\x07"), 4)
        self.assertEqual(tui_text.visible_width("\x1b_pi:c\x07abc"), 3)

    def test_combining_marks_are_zero_width(self) -> None:
        self.assertEqual(tui_text.visible_width("e\u0301"), 1)

    def test_strip_ansi(self) -> None:
        self.assertEqual(tui_text.strip_ansi("\x1b[32m绿\x1b[0m字"), "绿字")


class TruncateTests(unittest.TestCase):
    def test_keeps_ansi_and_closes(self) -> None:
        out = tui_text.truncate("\x1b[31mabcdef\x1b[0m", 3)
        self.assertEqual(tui_text.visible_width(out), 3)
        self.assertIn("\x1b[31m", out)
        self.assertTrue(out.endswith("\x1b[0m"))

    def test_wide_chars_do_not_split(self) -> None:
        out = tui_text.truncate("中文中文", 3)
        self.assertLessEqual(tui_text.visible_width(out), 3)

    def test_no_truncate_when_fits(self) -> None:
        self.assertEqual(tui_text.truncate("abc", 5), "abc")


class WrapTests(unittest.TestCase):
    def test_cjk_breaks_per_char(self) -> None:
        lines = tui_text.wrap("中文中文中文", 4)
        self.assertEqual(lines, ["中文", "中文", "中文"])

    def test_prefers_space_break(self) -> None:
        lines = tui_text.wrap("aaa bbb ccc", 7)
        self.assertEqual(lines[0].rstrip(), "aaa bbb")

    def test_preserves_newlines(self) -> None:
        self.assertEqual(tui_text.wrap("a\nb", 10), ["a", "b"])

    def test_reapplies_style_on_wrapped_lines(self) -> None:
        lines = tui_text.wrap("\x1b[31m中文中文\x1b[0m", 4)
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[1].startswith("\x1b[31m"), lines[1])

    def test_style_survives_literal_newlines(self) -> None:
        """回归：`\\n` 分段时样式状态必须延续，否则第二段会变回默认色。"""
        lines = tui_text.wrap("\x1b[33m[思考] \x1b[0m\x1b[2m第一段\n第二段\n第三段\x1b[0m", 60)
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].startswith("\x1b[33m"))
        for line in lines[1:]:
            self.assertTrue(line.startswith("\x1b[2m"), line)

    def test_style_survives_newline_then_width_break(self) -> None:
        lines = tui_text.wrap("\x1b[2m甲\n乙乙乙乙乙乙乙乙乙乙乙\x1b[0m", 8)
        self.assertTrue(all(line.startswith("\x1b[2m") for line in lines), lines)
        self.assertEqual(len(lines), 4)  # 甲 + 11 个乙按每行 4 个折成 3 行

    def test_reset_stops_carrying_style(self) -> None:
        lines = tui_text.wrap("\x1b[2m甲\x1b[0m\n乙", 40)
        self.assertFalse(lines[1].startswith("\x1b[2m"), lines[1])


class SliceTests(unittest.TestCase):
    def test_slice_by_columns(self) -> None:
        self.assertEqual(tui_text.slice_columns("abcdef", 2, 3), "cde")
        self.assertEqual(tui_text.slice_columns("中文字", 2, 2), "文")


class CoverColumnsTests(unittest.TestCase):
    """把一段文字盖在指定列上：起始列恒不变，被切开的双宽字整个隐藏。"""

    def visible(self, text: str) -> str:
        return tui_text.strip_ansi(text)

    def test_ascii_outside_untouched(self) -> None:
        self.assertEqual(self.visible(tui_text.cover_columns("abcdef", 2, "XY")), "abXYef")

    def test_patch_keeps_its_column_over_wide_chars(self) -> None:
        """回归：边界上的半个全角字被丢掉后，`patch` 曾整体左移一格。"""
        for base in ("答答答答", "a答答答"):
            out = self.visible(tui_text.cover_columns(base, 3, "XY"))
            self.assertEqual(tui_text.visible_width(out), tui_text.visible_width(base), base)
            self.assertEqual(tui_text.visible_width(out[: out.index("X")]), 3, base)

    def test_half_covered_wide_char_becomes_blank(self) -> None:
        out = self.visible(tui_text.cover_columns("答答", 1, "XY"))
        self.assertEqual(out, " XY ")

    def test_style_of_the_left_part_does_not_leak_into_patch(self) -> None:
        raw = tui_text.cover_columns("\x1b[2mab\x1b[0mcd", 2, "XY")
        head = raw.split("XY")[0]
        self.assertTrue(head.endswith("\x1b[0m"), repr(head))


class FakeTerminalTests(unittest.TestCase):
    def test_absolute_positioning_and_erase(self) -> None:
        term = FakeTerminal(10, 3)
        term.start()
        term.write("\x1b[2;1H\x1b[2Kabc")
        self.assertEqual(term.screen_lines()[1], "abc")

    def test_wide_char_takes_two_cells(self) -> None:
        term = FakeTerminal(10, 2)
        term.start()
        term.write("\x1b[1;1H中文")
        self.assertEqual(term.screen_lines()[0], "中文")
        self.assertEqual(term.column, 4)

    def test_cursor_visibility(self) -> None:
        term = FakeTerminal(10, 2)
        term.start()
        term.write("\x1b[?25l")
        self.assertFalse(term.cursor_visible)
        term.write("\x1b[?25h")
        self.assertTrue(term.cursor_visible)


class ScreenTests(unittest.TestCase):
    def make(self, width: int = 20, height: int = 4) -> tuple[Screen, FakeTerminal]:
        term = FakeTerminal(width, height)
        term.start()
        return Screen(term), term

    def test_put_appears_on_terminal(self) -> None:
        screen, term = self.make()
        screen.begin()
        screen.put(0, "第一行")
        screen.put(2, "third")
        screen.flush()
        self.assertEqual(term.screen_lines()[0], "第一行")
        self.assertEqual(term.screen_lines()[1], "")
        self.assertEqual(term.screen_lines()[2], "third")

    def test_overlong_line_is_truncated(self) -> None:
        screen, term = self.make(width=10)
        screen.begin()
        screen.put(0, "abcdefghijklmnop")
        screen.flush()
        self.assertEqual(tui_text.visible_width(term.screen_lines()[0]), 10)

    def test_only_changed_rows_are_written(self) -> None:
        screen, term = self.make()
        screen.begin()
        for row in range(4):
            screen.put(row, f"row{row}")
        screen.flush()
        first_frame = screen.written_rows
        self.assertEqual(first_frame, 4)

        screen.begin()
        for row in range(4):
            screen.put(row, f"row{row}")
        screen.put(2, "changed")
        screen.flush()
        self.assertEqual(screen.written_rows - first_frame, 1)

    def test_second_identical_frame_writes_nothing(self) -> None:
        screen, term = self.make()
        screen.begin()
        screen.put(0, "same")
        screen.flush()
        before = len(term.raw_writes)
        screen.begin()
        screen.put(0, "same")
        screen.flush()
        self.assertEqual(len(term.raw_writes), before + 1)  # 只有那个同步输出的空帧
        self.assertIn("2026h", term.raw_writes[-1])

    def test_writes_are_wrapped_in_synchronized_output(self) -> None:
        screen, term = self.make()
        screen.begin()
        screen.put(0, "x")
        screen.flush()
        self.assertTrue(term.raw_writes[-1].startswith("\x1b[?2026h"))
        self.assertTrue(term.raw_writes[-1].endswith("\x1b[?2026l"))

    def test_cursor_position_is_emitted(self) -> None:
        screen, term = self.make()
        screen.begin()
        screen.flush(cursor=(1, 3))
        self.assertEqual(term.cursor_position(), (1, 3))
        self.assertTrue(term.cursor_visible)

    def test_cursor_hidden_when_none(self) -> None:
        screen, term = self.make()
        screen.begin()
        screen.flush(cursor=None)
        self.assertFalse(term.cursor_visible)

    def test_resize_invalidates_diff_base(self) -> None:
        screen, term = self.make(width=20)
        screen.begin()
        screen.put(0, "x")
        screen.flush()
        term.resize(10, 3)
        self.assertTrue(screen.begin())
        screen.put(0, "y")
        screen.flush()
        self.assertEqual(term.screen_lines()[0], "y")

    def test_hline_fills_width(self) -> None:
        screen, term = self.make(width=6, height=2)
        screen.begin()
        screen.hline(0)
        screen.flush()
        self.assertEqual(term.screen_lines()[0], "─" * 6)


if __name__ == "__main__":
    unittest.main()

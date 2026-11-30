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
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from chatcli import config, console  # noqa: E402
from chatcli.tui.app import App, NullDock, StatusInfo  # noqa: E402
from chatcli.tui.terminal import FakeTerminal  # noqa: E402
from chatcli.tui.text import strip_ansi, visible_width  # noqa: E402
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
        # 不插空行：思考与回答是同一次输入的两个产物，隔开就像两段话了
        self.assertIn("[回答] 答案", lines[1])

    def test_nothing_rendered_while_waiting_for_the_first_chunk(self) -> None:
        """任务刚下、第一个 chunk 还没到时不挂 `[回答] ▍`：它会在开思考的一瞬间闪一下。"""
        entry = MessageEntry("assistant")
        self.assertEqual(entry.render(40), [])
        # 整轮没正文（报错/空回答）：也不该在屏幕上留一行空的 `[回答] `
        entry.finish()
        self.assertEqual(entry.render(40), [])

    def test_no_empty_answer_line_while_only_thinking(self) -> None:
        """思考阶段不该在 `[思考] …` 下面挂一行空的 `[回答] ▍`（与行模式对齐）。"""
        entry = MessageEntry("assistant")
        entry.append("想一下", reasoning=True)
        lines = entry.render(40)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("[思考] 想一下", lines[0])
        self.assertNotIn("[回答]", lines[0])
        # 第一个正文 chunk 到货，`[回答] …▍` 才出现在思考块下面
        entry.append("答")
        lines = entry.render(40)
        self.assertEqual(len(lines), 2, lines)
        self.assertIn("[回答] 答▍", lines[1])
        entry.finish()
        self.assertIn("[回答] 答", entry.render(40)[1])

    def test_hidden_reasoning_renders_nothing_until_content(self) -> None:
        """隐藏思考时连 `[回答] ▍` 也不留；存活信号看输入框上边框的转圈。"""
        entry = MessageEntry("assistant")
        entry.append("想一下", reasoning=True)
        with mock.patch.object(config, "SHOW_REASONING", False):
            self.assertEqual(entry.render(40), [])
        entry.append("答")
        with mock.patch.object(config, "SHOW_REASONING", False):
            self.assertEqual([strip_ansi(line) for line in entry.render(40)], ["[回答] 答▍"])

    def test_replay_empty_answer_still_shows_the_placeholder(self) -> None:
        """重放里的空回答靠 placeholder 占位，不能被“没正文就不画”误伤。"""
        entry = MessageEntry("assistant", placeholder="（空，未进入上下文）")
        entry.finish()
        self.assertEqual(len(entry.render(40)), 1)
        self.assertIn("空，未进入上下文", entry.render(40)[0])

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


class MessageNewlineMergeTests(unittest.TestCase):
    """消息渲染时合并连续换行；思考与回答各并各的。"""

    def message(self, role: str, text: str = "", reasoning: str = "") -> MessageEntry:
        entry = MessageEntry(role)
        if reasoning:
            entry.append(reasoning, reasoning=True)
        entry.append(text)
        entry.finish()
        return entry

    def test_user_body_merges_consecutive_newlines(self) -> None:
        entry = self.message("user", "第一段\n\n第二段")
        self.assertEqual(entry.render(40), ["你 > 第一段", "第二段"])

    def test_reasoning_and_answer_merge_independently(self) -> None:
        entry = self.message("assistant", "答一\n\n答二", reasoning="想一\n\n想二")
        self.assertEqual(
            entry.render(40),
            ["[思考] 想一", "想二", "[回答] 答一", "答二"],
        )

    def test_switch_off_keeps_blank_lines(self) -> None:
        entry = self.message("user", "第一段\n\n第二段")
        with mock.patch.object(config, "MERGE_CONSECUTIVE_NEWLINES", False):
            self.assertEqual(entry.render(40), ["你 > 第一段", "", "第二段"])


class MessageSpacingTests(unittest.TestCase):
    """消息之间的空行：只给消息留，notice 不前插，上一行已空就不重复插。"""

    def message(self, role: str, text: str) -> MessageEntry:
        entry = MessageEntry(role)
        entry.append(text)
        entry.finish()
        return entry

    def test_blank_line_between_question_and_answer(self) -> None:
        transcript = Transcript()
        transcript.add(self.message("user", "问"))
        transcript.add(self.message("assistant", "答"))
        self.assertEqual(transcript.window(40, 0, 10), ["你 > 问", "", "[回答] 答"])

    def test_blank_line_before_the_next_question(self) -> None:
        transcript = Transcript()
        transcript.add(self.message("user", "第一问"))
        transcript.add(self.message("assistant", "答"))
        transcript.add(self.message("user", "第二问"))
        self.assertEqual(
            transcript.window(40, 0, 10),
            ["你 > 第一问", "", "[回答] 答", "", "你 > 第二问"],
        )

    def test_no_double_blank_after_an_empty_block(self) -> None:
        """头部块（print_header）本来就以空行收尾，不能再补一个。"""
        transcript = Transcript()
        transcript.add(BlockEntry(""))
        transcript.add(self.message("user", "问"))
        self.assertEqual(
            [strip_ansi(line) for line in transcript.window(40, 0, 10)], ["", "你 > 问"]
        )

    def test_notice_stays_attached_to_its_answer(self) -> None:
        """统计行必须紧贴它描述的那条回答。"""
        transcript = Transcript()
        transcript.add(self.message("assistant", "答"))
        transcript.add(NoticeEntry("  · 1.2s | 回答 1 字"))
        transcript.add(self.message("user", "下一问"))
        self.assertEqual(
            [strip_ansi(line) for line in transcript.window(40, 0, 10)],
            ["[回答] 答", "  · 1.2s | 回答 1 字", "", "你 > 下一问"],
        )

    def test_streaming_rebuild_keeps_a_single_blank(self) -> None:
        transcript = Transcript()
        transcript.add(self.message("user", "问"))
        answer = transcript.add(MessageEntry("assistant"))
        answer.append("答")
        transcript.height(40)
        for chunk in "案啊":
            answer.append(chunk)
            transcript.touch(answer)
        self.assertEqual(transcript.window(40, 0, 10), ["你 > 问", "", "[回答] 答案啊▍"])

    def test_rebuilding_from_the_first_entry_keeps_gaps(self) -> None:
        """空行归入新条目的 span：从头重建不能把空行留下或丢掉。"""
        transcript = Transcript()
        first = self.message("user", "第一问")
        transcript.add(first)
        transcript.add(self.message("assistant", "答"))
        transcript.add(self.message("user", "第二问"))
        transcript.height(40)
        first.append("（补）")
        transcript.touch(first)
        self.assertEqual(
            transcript.window(40, 0, 10),
            ["你 > 第一问（补）", "", "[回答] 答", "", "你 > 第二问"],
        )


class AppLayoutTests(unittest.TestCase):
    def make(self, width: int = 40, height: int = 12) -> tuple[App, FakeTerminal, Transcript, NullDock]:
        term = FakeTerminal(width, height)
        term.start()
        transcript = Transcript()
        dock = NullDock()
        app = App(term, transcript, dock)
        app.status = StatusInfo(left="模型", middle="上下文", right="生成中")
        return app, term, transcript, dock

    def test_four_segments_are_placed(self) -> None:
        app, term, transcript, dock = self.make()
        transcript.add(BlockEntry("hello"))
        app.render_frame()
        lines = term.screen_lines()
        self.assertEqual(lines[0], "hello")
        self.assertEqual(set(lines[8]), {"─"})   # 输入区上边框
        self.assertEqual(set(lines[10]), {"─"})  # 输入区下边框
        self.assertIn("模型", lines[11])         # 状态行：屏幕最后一行

    def test_status_line_sits_below_the_input_box(self) -> None:
        """回归：状态行曾经夹在转录区与输入区中间，把「刚说的话」和「正要打的字」隔开。"""
        app, term, _transcript, _dock = self.make(height=10)
        app.render_frame()
        lines = term.screen_lines()
        self.assertEqual(set(lines[-2]), {"─"})  # 输入区下边框
        self.assertIn("模型", lines[-1])

    def test_status_dim_covers_only_the_static_part(self) -> None:
        """左侧常量走 DIM，右侧（生成中/flash）保持默认亮度。"""
        app, _term, _transcript, _dock = self.make()
        app.status = StatusInfo(left="模型", middle="上下文", right="生成中")
        app.render_frame()
        row = app.screen.lines[-1]
        self.assertTrue(row.startswith("\x1b[2m"), repr(row))
        self.assertIn("模型 上下文\x1b[0m", row)
        self.assertTrue(row.endswith("生成中"), repr(row))
        self.assertNotIn("\x1b[2m", row.rsplit("\x1b[0m", 1)[-1])

    def test_flash_is_not_dimmed(self) -> None:
        app, _term, _transcript, _dock = self.make()
        app.flash("已复制 40 字")
        app.render_frame()
        tail = app.screen.lines[-1].rsplit("\x1b[0m", 1)[-1]
        self.assertIn("已复制 40 字", tail)
        self.assertNotIn("\x1b[2m", tail)

    def test_cursor_sits_in_dock(self) -> None:
        app, term, transcript, dock = self.make()
        app.render_frame()
        row, _col = term.cursor_position()
        self.assertEqual(row, 9)  # 输入区正文那一行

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
        self.assertIn("点击移动至最下", lines[3])  # 最后一条转录行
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
        self.assertNotIn("点击移动至最下", "\n".join(term.screen_lines()))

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
        self.assertIn("已复制 128 字", term.screen_lines()[11])

    def test_resize_rewraps(self) -> None:
        app, term, transcript, _dock = self.make(width=40, height=8)
        transcript.add(BlockEntry("中文中文中文中文中文中文"))
        app.render_frame()
        self.assertEqual(term.screen_lines()[0].count("中"), 6)
        visible = term.screen_lines()[: app.transcript_height()]
        self.assertEqual(len([line for line in visible if "中" in line]), 1)
        term.resize(12, 8)
        app.render_frame()
        self.assertLessEqual(visible_width(term.screen_lines()[0]), 12)
        visible = term.screen_lines()[: app.transcript_height()]
        self.assertGreater(len([line for line in visible if "中" in line]), 1)

    def test_jump_label_is_dimmed_but_isolated_from_background(self) -> None:
        """标记自己叠一层 DIM；左侧背景的样式仍不能漏进来。"""
        app, term, transcript, _dock = self.make(height=8)
        app.status = StatusInfo(left="x")
        for index in range(6):
            transcript.add(NoticeEntry(f"[提示] 第 {index} 条"))
        app.render_frame()
        app.scroll_to_top()
        app.render_frame()
        target = 3  # 最后一条转录行
        raw = app.screen.lines[target]
        self.assertIn("点击移动至最下", raw)
        head = raw.split("\x1b[7m")[0]
        self.assertTrue(head.endswith("\x1b[0m"), repr(head))
        patch = raw.split("\x1b[7m", 1)[1]
        self.assertIn(console.DIM, patch)

    def test_scrollbar_cells_are_dimmed(self) -> None:
        app, _term, transcript, _dock = self.make(height=8)
        for index in range(10):
            transcript.add(BlockEntry(f"line{index}"))
        app.render_frame()
        self.assertTrue(app._scrollbar_chars)
        for cell in app._scrollbar_chars:
            self.assertTrue(cell.startswith(console.DIM), repr(cell))
            self.assertTrue(cell.endswith(console.RESET), repr(cell))

    def test_hovering_scrollbar_thickens_only_the_thumb(self) -> None:
        app, _term, transcript, _dock = self.make(height=8)
        for index in range(10):
            transcript.add(BlockEntry(f"line{index}"))
        app.render_frame()
        geometry = app.scrollbar_geometry()
        self.assertIsNotNone(geometry)
        column, _top, _track, thumb_top, thumb_h = geometry  # type: ignore[misc]
        track_rows = [
            row for row in range(app.transcript_height())
            if not thumb_top <= row < thumb_top + thumb_h
        ]

        app.update_scrollbar_hover(column, thumb_top)
        app.render_frame()
        self.assertTrue(app.scrollbar_hover)
        self.assertEqual(strip_ansi(app._scrollbar_chars[thumb_top]), "█")
        for row in track_rows:
            self.assertEqual(strip_ansi(app._scrollbar_chars[row]), "│")

        app.update_scrollbar_hover(column - 1, thumb_top)
        app.render_frame()
        self.assertFalse(app.scrollbar_hover)
        self.assertEqual(strip_ansi(app._scrollbar_chars[thumb_top]), "┃")

    def test_scrolling_away_does_not_add_arrow_to_status(self) -> None:
        app, term, transcript, _dock = self.make(height=8)
        for index in range(10):
            transcript.add(BlockEntry(f"line{index}"))
        app.render_frame()
        app.scroll_to_top()
        app.render_frame()
        self.assertFalse(app.follow)
        self.assertNotIn("↓", term.screen_lines()[-1])

    def test_jump_label_column_is_stable_over_wide_chars(self) -> None:
        """回归：标记左侧的全角字被边界切开时，那半个字被丢掉会让标记整体左移一格。"""
        columns = []
        for filler in ("a", "答"):
            # 34 列 → 排版宽 33，标记宽 29 ⇒ 起始列 2；开头的 ASCII 字把后面的全角字顶到奇数位，
            # 正好让第 2 列落在一个全角字的中间。
            app, term, transcript, _dock = self.make(width=34, height=8)
            transcript.add(BlockEntry("a" + filler * 40))
            for index in range(10):
                transcript.add(BlockEntry(f"{filler} 第 {index} 行"))
            app.render_frame()
            app.scroll_to_top()
            app.render_frame()
            visible = strip_ansi(term.screen_lines()[app.transcript_height() - 1])
            columns.append(visible_width(visible[: visible.index("↓")]))
            self.assertEqual(columns[-1], app._jump_rect[1] + 1, visible)
        self.assertEqual(columns[0], columns[1], "标记列位置不该跟着底下的字走")

    def test_status_survives_narrow_width(self) -> None:
        app, term, _transcript, _dock = self.make(width=8, height=6)
        app.status = StatusInfo(left="模型名", middle="上下文很多", right="生成中")
        app.render_frame()
        self.assertLessEqual(visible_width(term.screen_lines()[-1]), 8)

    def test_status_keeps_left_when_middle_does_not_fit(self) -> None:
        app, _term, _transcript, _dock = self.make(width=8, height=6)
        app.status = StatusInfo(left="模型名", middle="上下文很多", right="")
        app.render_frame()
        row = app.screen.lines[-1]
        self.assertIn("模型名", row)
        self.assertNotIn("上下文", row)
        self.assertTrue(row.startswith("\x1b[2m"), repr(row))


class AnimatedDock:
    """带 `animation_frame()` 的假 dock；frame=None 表示动画停了。"""

    def __init__(self, frame: int | None = 0) -> None:
        self.frame: int | None = frame

    def render(self, width: int) -> list[str]:
        return ["─" * width, "⠋", "─" * width]

    def cursor(self) -> tuple[int, int] | None:
        return 1, 0

    def animation_frame(self) -> int | None:
        return self.frame


class AnimationThrottleTests(unittest.TestCase):
    """转圈靠 App 重绘才动；不能因此变成 60fps 常亮重绘。"""

    def make(self, dock) -> tuple[App, FakeTerminal]:
        term = FakeTerminal(40, 12)
        term.start()
        app = App(term, Transcript(), dock)
        app.render_frame()
        return app, term

    def test_frame_change_marks_dirty_once(self) -> None:
        dock = AnimatedDock()
        app, _term = self.make(dock)
        self.assertFalse(app.dirty)
        dock.frame = 1
        self.assertTrue(app.dirty)
        app.render_frame()
        self.assertFalse(app.dirty, "同一帧号不该反复重绘")
        dock.frame = 2
        self.assertTrue(app.dirty)

    def test_stopping_the_animation_restores_still_frames(self) -> None:
        dock = AnimatedDock()
        app, _term = self.make(dock)
        dock.frame = None   # 本轮结束：Editor.activity 被清掉，帧号变 None
        app.render_frame()
        self.assertFalse(app.dirty)

    def test_request_render_still_works(self) -> None:
        app, _term = self.make(NullDock())
        self.assertFalse(app.dirty)
        app.request_render()
        self.assertTrue(app.dirty)
        app.render_frame()
        self.assertFalse(app.dirty)

    def test_null_dock_without_animation_api_is_fine(self) -> None:
        """`animation_frame()` 是可选的：没它就用 `getattr` 取 None，不报错。"""
        app, _term = self.make(NullDock())
        self.assertIsNone(app.animation_frame())
        self.assertFalse(app.dirty)


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""输入层、编辑器、TUI 适配器的测试。

输入层的用例直接拿真机实测到的字节序列当素材（下面的 `PROBE` 常量）—— 那是 Windows
Terminal 真实发出来的东西，比自己臆造的序列可靠。
"""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main as entry  # noqa: E402
from chatcli import config, console, presets, tree, ui  # noqa: E402
from chatcli.sessions import Session  # noqa: E402
from chatcli.tui.adapter import Exit, Interrupt, Submit, ToggleReasoning, TuiUI  # noqa: E402
from chatcli.tui import adapter  # noqa: E402
from chatcli.tui.activity import FRAMES, Activity  # noqa: E402
from chatcli.tui.editor import Completion, Editor  # noqa: E402
from chatcli.tui.input import Key, Mouse, Paste, classify, split_sequences  # noqa: E402
from chatcli.tui.terminal import FakeTerminal  # noqa: E402
from chatcli.tui.text import visible_width  # noqa: E402
from chatcli.tui.text import strip_ansi as strip_text  # noqa: E402


def unsaved_session(entries: list[dict], prompt: str = "提示词") -> Session:
    """构造只存在于内存里的会话（测试用，避免往真实的 sessions/ 写文件）。"""
    session = Session(
        Session.create(prompt, model_preset="test.json", thinking=True).header, entries
    )
    session.leaf = entries[-1]["id"] if entries else None
    return session


# 有些用例会走 print_header / `/new`，它们要求运行时已经激活了 preset。
# 这里给整个模块一份临时预设，避免碰真实的 presets/。
_TMP: tempfile.TemporaryDirectory | None = None


def setUpModule() -> None:
    global _TMP
    _TMP = tempfile.TemporaryDirectory()
    config.PRESETS_DIR = Path(_TMP.name) / "presets"
    presets.reset_state()
    presets.write_default("test.json", api_key="k", base_url="https://gw.example/v1")
    presets.activate("test.json")


def tearDownModule() -> None:
    presets.reset_state()
    if _TMP is not None:
        _TMP.cleanup()

# 探针实测：Ctrl+End、左键按下/松开、滚轮上×2、右键、粘贴、Esc
PROBE = (
    "\x1b[1;5F"
    "\x1b[<0;45;26M\x1b[<0;45;26m"
    "\x1b[<64;45;26M\x1b[<64;45;26M"
    "\x1b[<2;45;26M\x1b[<2;45;26m"
    "\x1b[200~python _probe\\console_probe.py --interactive\x1b[201~"
    "\x1b[<2;45;26M\x1b[<2;45;26m"
)


class SplitTests(unittest.TestCase):
    def test_probe_log_parses_completely(self) -> None:
        events, remainder = split_sequences(PROBE)
        self.assertEqual(remainder, "")
        self.assertEqual(classify(events[0].data), "ctrl+end")
        self.assertIsInstance(events[1], Mouse)
        self.assertEqual(events[1].kind, "press")
        self.assertEqual(events[1].button, 0)
        self.assertEqual((events[1].x, events[1].y), (44, 25))  # 1-based → 0-based
        self.assertEqual(events[2].kind, "release")
        self.assertEqual(events[3].kind, "wheel")
        self.assertEqual(events[3].button, 64)
        self.assertIsInstance(events[7], Paste)
        self.assertEqual(events[7].text, "python _probe\\console_probe.py --interactive")

    def test_motion_without_button_is_move(self) -> None:
        events, _ = split_sequences("\x1b[<35;45;26M")
        self.assertEqual(events, [Mouse("move", 3, 44, 25)])

    def test_motion_with_button_is_drag(self) -> None:
        events, _ = split_sequences("\x1b[<32;45;26M")
        self.assertEqual(events, [Mouse("drag", 0, 44, 25)])

    def test_partial_sequence_is_buffered(self) -> None:
        events, remainder = split_sequences("\x1b[<0;45")
        self.assertEqual(events, [])
        self.assertEqual(remainder, "\x1b[<0;45")
        events, remainder = split_sequences(remainder + ";26M")
        self.assertEqual(len(events), 1)
        self.assertEqual(remainder, "")

    def test_lone_esc_is_incomplete(self) -> None:
        events, remainder = split_sequences("\x1b")
        self.assertEqual(events, [])
        self.assertEqual(remainder, "\x1b")

    def test_paste_split_across_chunks(self) -> None:
        events, remainder = split_sequences("\x1b[200~hello\nworld")
        self.assertEqual(events, [])
        events, remainder = split_sequences(remainder + "\x1b[201~")
        self.assertEqual(remainder, "")
        self.assertEqual(events, [Paste("hello\nworld")])

    def test_plain_text_stays_together(self) -> None:
        events, _ = split_sequences("你好abc")
        self.assertEqual(events, [Key("你好abc")])

    def test_esc_then_mouse_motion_keeps_both(self) -> None:
        """回归：按 Esc 的同时动鼠标，不能把 `[<35;61;31M` 当正文插进输入区。"""
        events, remainder = split_sequences("\x1b\x1b[<35;61;31M")
        self.assertEqual(remainder, "")
        self.assertEqual(events, [Key("\x1b"), Mouse("move", 3, 60, 30)])

    def test_esc_then_arrow_key_keeps_both(self) -> None:
        events, remainder = split_sequences("\x1b\x1b[A")
        self.assertEqual(remainder, "")
        self.assertEqual(events, [Key("\x1b"), Key("\x1b[A")])

    def test_two_escs_flush_only_the_first(self) -> None:
        """第二个 ESC 可能是一个序列的开头，所以先留在缓冲里等超时。"""
        events, remainder = split_sequences("\x1b\x1b")
        self.assertEqual(events, [Key("\x1b")])
        self.assertEqual(remainder, "\x1b")

    def test_batched_control_keys_stay_separate(self) -> None:
        """回归：两个控制键挤在同一次 read 里时，不能被并成一段 text。

        并起来后 `classify()` 认不出控制码，会把它当正文插进输入区——而且这些字符
        `char_width=0`，屏幕上看不见，能一路进会话与发给模型的上下文。
        """
        for raw in ("\x03\x03", "\r\r", "\x7f\x7f", "\x01\x05"):
            with self.subTest(raw=raw):
                events, remainder = split_sequences(raw)
                self.assertEqual(remainder, "")
                self.assertEqual(events, [Key(char) for char in raw])

    def test_control_byte_splits_text_run(self) -> None:
        events, _ = split_sequences("ab\x03")
        self.assertEqual(events, [Key("ab"), Key("\x03")])

    def test_newline_inside_a_bulk_chunk_is_a_key(self) -> None:
        """`\\n` 不再算正文：未括起来的多行输入也应该逐键处理。"""
        events, _ = split_sequences("a\nb")
        self.assertEqual(events, [Key("a"), Key("\n"), Key("b")])

    def test_unmapped_control_byte_is_not_text(self) -> None:
        """没登记的控制码（Ctrl+V 的 0x16 之类）宁可不做事，也不能当正文。"""
        for raw in ("\x16", "\x00", "\x14"):
            with self.subTest(raw=raw):
                self.assertEqual(classify(raw), "unknown")

    def test_classify_common_keys(self) -> None:
        self.assertEqual(classify("\r"), "enter")
        self.assertEqual(classify("\x03"), "ctrl+c")
        self.assertEqual(classify("\x12"), "ctrl+r")
        self.assertEqual(classify("\x1b[A"), "up")
        self.assertEqual(classify("\x1b[1;5C"), "ctrl+right")
        self.assertEqual(classify("\x1b"), "esc")
        self.assertEqual(classify("a"), "text")
        self.assertEqual(classify("中"), "text")


class ReaderStreamTests(unittest.TestCase):
    """读线程整条链路：4096 的读边界切在汉字中间时不能变成 `�`。"""

    def test_utf8_char_split_across_reads_is_reassembled(self) -> None:
        import os

        from chatcli.tui.input import InputReader

        read_fd, write_fd = os.pipe()
        reader = InputReader(fd=read_fd)
        data = "中".encode("utf-8")
        os.write(write_fd, data[:2])
        reader.start()
        time.sleep(0.1)          # 让读线程先把前 2 字节当成一整块收走
        os.write(write_fd, data[2:])
        deadline = time.monotonic() + 2.0
        events: list = []
        while not events and time.monotonic() < deadline:
            events = reader.poll()
            time.sleep(0.01)
        os.close(write_fd)
        reader.stop()
        os.close(read_fd)
        self.assertEqual(events, [Key("中")])


class EditorHeightTests(unittest.TestCase):
    """回归：输入区曾经会因为变高（或多行 + 补全列表）把下边框截掉。"""

    def make(self, rows: int = 24) -> Editor:
        return Editor(commands=[Completion("/help")], rows_provider=lambda: rows)

    def test_borders_survive_tall_input(self) -> None:
        for rows in (12, 24, 40):
            editor = self.make(rows)
            editor.set_text("\n".join(str(i) for i in range(40)))
            lines = editor.render(40)
            # 有隐藏行时上边框会变成 “ ↑ N more ───”，所以只断言它仍是边框那一行
            self.assertIn("─", lines[0], (rows, lines[0]))
            self.assertIn("─", lines[-1], (rows, lines[-1]))
            self.assertEqual(visible_width(lines[0]), 40)
            self.assertEqual(visible_width(lines[-1]), 40)
            self.assertLessEqual(len(lines), max(3, rows - 3))

    def test_completion_list_is_capped(self) -> None:
        editor = Editor(
            commands=[Completion(f"/cmd{i}", "说明") for i in range(20)],
            rows_provider=lambda: 10,
        )
        editor.set_text("/")
        editor.handle("\t")
        lines = editor.render(40)
        self.assertLessEqual(len(lines), max(3, 10 - 3))
        self.assertEqual(set(lines[0]), {"─"})


class _Clock:
    """可拨的时钟：黄金画面测试不要靠 sleep 去撞 80ms 的边界。"""

    def __init__(self, now: float = 500.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class ActivityTests(unittest.TestCase):
    """阶段机：只进不退、切阶段不重置转圈（排版在 BorderActivityTests）。"""

    def test_starts_waiting(self) -> None:
        activity = Activity(clock=lambda: 100.0)
        self.assertEqual(activity.label, "等待中")
        self.assertEqual(activity.frame(), "⠋")

    def test_reasoning_then_content(self) -> None:
        activity = Activity(clock=lambda: 100.0)
        activity.advance(True)
        self.assertEqual(activity.label, "思考中")
        activity.advance(False)
        self.assertEqual(activity.label, "回答中")

    def test_never_goes_back_to_thinking(self) -> None:
        """上游会在正文之后补一段思考（interleaved / 思考块回放），阶段不能倒退。"""
        activity = Activity(clock=lambda: 100.0)
        activity.advance(False)
        activity.advance(True)
        self.assertEqual(activity.label, "回答中")

    def test_content_first_skips_thinking(self) -> None:
        """`/think off` 的模型第一个 chunk 就是正文，不该先演一帧「思考中」。"""
        activity = Activity(clock=lambda: 100.0)
        activity.advance(False)
        self.assertEqual(activity.label, "回答中")

    def test_frames_advance_with_time(self) -> None:
        start = 100.0
        activity = Activity(clock=lambda: start)
        self.assertEqual(activity.frame_index(), 0)
        self.assertEqual(activity.frame(start + 0.081), FRAMES[1])
        self.assertEqual(activity.frame(start + 0.165), FRAMES[2])
        self.assertEqual(activity.frame(start + 0.79), FRAMES[9])
        self.assertEqual(activity.frame(start + 0.81), FRAMES[0])   # 绕回第 0 帧

    def test_phase_change_does_not_reset_the_spinner(self) -> None:
        """pi 的 `Loader` 整轮存活，`setMessage()` 不动 `currentFrame`，照搬。"""
        start = 100.0
        activity = Activity(clock=lambda: start)
        activity.advance(True)
        self.assertEqual(activity.frame(start + 0.33), FRAMES[4])
        activity.advance(False)
        self.assertEqual(activity.frame(start + 0.33), FRAMES[4])

    def test_clock_going_backwards_keeps_frame_zero(self) -> None:
        activity = Activity(clock=lambda: 100.0)
        self.assertEqual(activity.frame_index(50.0), 0)


class BorderActivityTests(unittest.TestCase):
    """输入框上边框的活动指示：排版照搬 pi 的 `CustomEditor.renderTopBorder`。"""

    def make(self, *, hidden_rows: int = 0) -> tuple[Editor, _Clock]:
        clock = _Clock()
        editor = Editor(rows_provider=lambda: 24, clock=clock)
        if hidden_rows:
            # 40 行文本 + 24 行终端 → 可视 7 行，光标在末尾，上方藏 33 行
            editor.set_text("\n".join(str(i) for i in range(40)))
        return editor, clock

    @staticmethod
    def cyan(text: str) -> str:
        return f"{console.CYAN}{text}{console.RESET}"

    def test_idle_border_is_plain_and_centered(self) -> None:
        editor, _clock = self.make()
        self.assertEqual(editor.render(20)[0], "─" * 20)
        self.assertIsNone(editor.animation_frame())
        # 有隐藏行时标签居中（与 pi 的 createScrollBorder 一致），而不是贴左端
        editor.set_text("\n".join(str(i) for i in range(40)))
        row = strip_text(editor.render(20)[0])
        self.assertEqual(row, "─" * 4 + " ↑ 33 more " + "─" * 5)

    def test_waiting_phase_on_the_left(self) -> None:
        editor, _clock = self.make()
        editor.start_activity()
        self.assertEqual(
            editor.render(40)[0],
            "── " + self.cyan("⠋ 等待中") + " " + "─" * 28,
        )
        self.assertEqual(visible_width(editor.render(40)[0]), 40)

    def test_phases_change_the_label(self) -> None:
        editor, _clock = self.make()
        editor.start_activity()
        editor.advance_activity(True)
        self.assertIn(self.cyan("⠋ 思考中"), editor.render(40)[0])
        editor.advance_activity(False)
        self.assertIn(self.cyan("⠋ 回答中"), editor.render(40)[0])
        self.assertEqual(editor.animation_frame(), 0)

    def test_spinner_advances_one_frame_per_80ms(self) -> None:
        editor, clock = self.make()
        editor.start_activity()
        clock.now += 0.081
        self.assertIn(self.cyan(FRAMES[1] + " 等待中"), editor.render(40)[0])
        self.assertEqual(editor.animation_frame(), 1)
        clock.now += 0.081
        self.assertEqual(editor.animation_frame(), 2)

    def test_overflow_label_is_centered_next_to_the_status(self) -> None:
        editor, _clock = self.make(hidden_rows=1)
        editor.start_activity()
        row = strip_text(editor.render(40)[0])
        # "── " + 状态(8) + " " + 2 格填充 + 居中的 " ↑ 33 more " + 15 格填充
        self.assertEqual(row, "── ⠋ 等待中 ── ↑ 33 more " + "─" * 15)
        self.assertIn(self.cyan("⠋ 等待中"), editor.render(40)[0])

    def test_overflow_wins_over_the_label_when_tight(self) -> None:
        """30 列：pi 会先丢文字、保住居中的 `↑ N more`（`renderSpinnerInBorder`）。"""
        editor, _clock = self.make(hidden_rows=1)
        editor.start_activity()
        row = strip_text(editor.render(30)[0])
        self.assertEqual(row, "── ⠋ ──── ↑ 33 more " + "─" * 10)
        self.assertNotIn("等待中", row)

    def test_very_narrow_border_keeps_only_the_spinner(self) -> None:
        """20 列：连"转圈+overflow"都放不下，pi 会连文字带标签一起丢。"""
        editor, _clock = self.make(hidden_rows=1)
        editor.start_activity()
        row = strip_text(editor.render(20)[0])
        self.assertEqual(row, "── ⠋ " + "─" * 15)
        self.assertNotIn("more", row)

    def test_border_width_always_exact(self) -> None:
        """任何宽度、有没有隐藏行、哪一种降级，都不能把边框撑宽或缩窄。"""
        for hidden_rows in (0, 1):
            for width in range(1, 61):
                editor, _clock = self.make(hidden_rows=hidden_rows)
                editor.start_activity()
                line = editor.render(width)[0]
                self.assertEqual(visible_width(line), width, (hidden_rows, width, line))

    def test_stopping_activity_restores_the_plain_border(self) -> None:
        editor, _clock = self.make()
        editor.start_activity()
        self.assertIn("等待中", editor.render(20)[0])
        editor.stop_activity()
        self.assertEqual(set(editor.render(20)[0]), {"─"})
        self.assertIsNone(editor.animation_frame())


class EditorTests(unittest.TestCase):
    def make(self, text: str = "") -> Editor:
        editor = Editor(commands=[Completion("/help", "帮助"), Completion("/history")])
        if text:
            editor.set_text(text)
        return editor

    def type_text(self, editor: Editor, data: str) -> None:
        for char in data:
            editor.handle(char)

    def test_insert_and_newline(self) -> None:
        editor = self.make()
        self.type_text(editor, "第一行")
        editor.handle("\n")  # ctrl+j
        self.type_text(editor, "第二行")
        self.assertEqual(editor.text, "第一行\n第二行")

    def test_enter_submits_without_newline(self) -> None:
        editor = self.make()
        self.type_text(editor, "abc")
        self.assertEqual(editor.handle("\r"), "submit")
        self.assertEqual(editor.text, "abc")

    def test_backspace_joins_lines(self) -> None:
        editor = self.make("ab\ncd")
        editor.row, editor.col = 1, 0
        editor.handle("\x7f")
        self.assertEqual(editor.text, "abcd")
        self.assertEqual((editor.row, editor.col), (0, 2))

    def test_ctrl_u_and_ctrl_k(self) -> None:
        editor = self.make("abcdef")
        editor.col = 3
        editor.handle("\x15")  # ctrl+u
        self.assertEqual(editor.text, "def")
        editor.handle("\x0b")  # ctrl+k
        self.assertEqual(editor.text, "")

    def test_history_up_down(self) -> None:
        editor = self.make()
        editor.remember("第一句")
        editor.remember("第二句")
        editor.handle("\x1b[A")
        self.assertEqual(editor.text, "第二句")
        editor.handle("\x1b[A")
        self.assertEqual(editor.text, "第一句")
        editor.handle("\x1b[B")
        self.assertEqual(editor.text, "第二句")

    def test_history_down_restores_draft(self) -> None:
        editor = self.make()
        editor.remember("旧")
        self.type_text(editor, "草稿")
        editor.handle("\x1b[A")
        self.assertEqual(editor.text, "旧")
        editor.handle("\x1b[B")
        self.assertEqual(editor.text, "草稿")

    def test_large_paste_is_folded_and_expanded(self) -> None:
        editor = self.make()
        big = "\n".join(f"line{i}" for i in range(20))
        editor.paste(big)
        self.assertIn("[paste #1 +20 lines]", editor.text)
        self.assertEqual(editor.submit_text(), big)

    def test_small_paste_inserts_inline(self) -> None:
        editor = self.make()
        editor.paste("abc\ndef")
        self.assertEqual(editor.text, "abc\ndef")

    def test_paste_strips_control_chars_but_keeps_newlines(self) -> None:
        editor = self.make()
        editor.paste("a\x00b\r\nc")
        self.assertEqual(editor.text, "ab\nc")

    def test_tab_completes_command(self) -> None:
        editor = self.make()
        self.type_text(editor, "/h")
        editor.handle("\t")
        self.assertEqual(editor.text, "/help")
        editor.handle("\t")
        self.assertEqual(editor.text, "/history")

    def test_render_has_borders_and_cursor(self) -> None:
        editor = self.make()
        self.type_text(editor, "hi")
        lines = editor.render(20)
        self.assertEqual(set(lines[0]), {"─"})
        self.assertEqual(set(lines[-1]), {"─"})
        self.assertIn("\x1b[7m", lines[1])
        row, col = editor.cursor()
        self.assertEqual(row, 1)
        self.assertEqual(col, 3)

    def test_completion_resets_when_typing_continues(self) -> None:
        editor = self.make()
        self.type_text(editor, "/h")
        editor.handle("\t")
        self.assertEqual(editor.text, "/help")
        self.type_text(editor, "x")  # 继续打字不是补全动作，循环应重置
        self.assertEqual(editor.text, "/helpx")
        self.assertEqual(editor._candidates(), [])

    def test_render_wraps_long_line(self) -> None:
        editor = self.make()
        self.type_text(editor, "中文" * 20)
        lines = editor.render(20)
        for line in lines:
            self.assertLessEqual(visible_width(line), 20, line)

    def test_scroll_indicator_when_too_tall(self) -> None:
        editor = self.make("\n".join(str(i) for i in range(20)))
        lines = editor.render(20)
        # 光标在最后一行，所以只有上方有隐藏行
        self.assertIn("↑", lines[0])

    def test_ctrl_d_deletes_forward(self) -> None:
        editor = self.make("abc")
        editor.col = 1
        editor.handle("\x04")
        self.assertEqual(editor.text, "ac")

    def test_editing_border_is_bright_blue(self) -> None:
        editor = self.make("原文本")
        editor.set_editing(True)
        lines = editor.render(20)
        for line in (lines[0], lines[-1]):
            self.assertTrue(line.startswith(console.BRIGHT_BLUE), repr(line))
            self.assertTrue(line.endswith(console.RESET), repr(line))
        editor.set_editing(False)
        self.assertEqual(set(editor.render(20)[0]), {"─"})

    def test_completion_can_be_disabled_for_edit_mode(self) -> None:
        editor = self.make()
        editor.set_completion_enabled(False)
        self.type_text(editor, "/h")
        self.assertIsNone(editor.handle("\t"))
        self.assertEqual(editor.text, "/h")
        editor.set_completion_enabled(True)
        editor.handle("\t")
        self.assertEqual(editor.text, "/help")


class AdapterTests(unittest.TestCase):
    def make(self, width: int = 40, height: int = 12):
        term = FakeTerminal(width, height)
        tui = TuiUI(terminal=term)
        term.start()
        events: list = []
        tui._handler = events.append
        return tui, term, events

    def test_typing_then_enter_emits_submit(self) -> None:
        tui, _term, events = self.make()
        for char in "hello":
            tui._handle_event(Key(char))
        tui._handle_event(Key("\r"))
        self.assertEqual(events, [Submit("hello")])
        self.assertEqual(tui.editor.text, "")

    def test_ctrl_c_clears_input_then_exits(self) -> None:
        tui, _term, events = self.make()
        for char in "abc":
            tui._handle_event(Key(char))
        tui._handle_event(Key("\x03"))
        self.assertEqual(tui.editor.text, "")
        self.assertEqual(events, [])
        tui._handle_event(Key("\x03"))
        self.assertEqual(events, [Exit()])

    def test_esc_is_interrupt_while_busy_and_tree_otherwise(self) -> None:
        tui, _term, events = self.make()
        tui.set_busy(True)
        tui._handle_event(Key("\x1b"))
        self.assertEqual(events, [Interrupt()])
        tui.set_busy(False)
        events.clear()
        tui._handle_event(Key("\x1b"))
        self.assertEqual(len(events), 1)
        self.assertEqual(type(events[0]).__name__, "ToggleTree")

    def test_ctrl_r_emits_toggle_reasoning(self) -> None:
        """Ctrl+R 只发高层事件：控制码不漏进输入区，也不吞掉已输入的文字。"""
        tui, _term, events = self.make()
        tui._handle_event(Key("abc"))
        tui._handle_event(Key("\x12"))
        self.assertEqual(events, [ToggleReasoning()])
        self.assertEqual(tui.editor.text, "abc")
        self.assertNotIn("\x12", tui.editor.text)

    def test_ctrl_r_does_nothing_in_edit_mode(self) -> None:
        tui, _term, events = self.make()
        tui.begin_edit("原消息")
        tui._handle_event(Key("\x12"))
        self.assertEqual(events, [])
        self.assertEqual(tui.editor.text, "原消息")

    def test_paste_event_goes_through_folding(self) -> None:
        tui, _term, _events = self.make()
        tui._handle_event(Paste("\n".join(f"x{i}" for i in range(15))))
        self.assertIn("[paste #1", tui.editor.text)

    def test_esc_with_mouse_motion_does_not_type_into_input(self) -> None:
        """回归：读线程分两块到货（裸 ESC + 鼠标移动）时，输入区不能多出字符。"""
        tui, _term, events = self.make()
        for event in tui.reader.feed("\x1b") + tui.reader.feed("\x1b[<35;61;31M"):
            tui._handle_event(event)
        self.assertEqual(tui.editor.text, "")
        self.assertEqual([type(item).__name__ for item in events], ["ToggleTree"])

    def test_batched_backspace_deletes_twice(self) -> None:
        """回归：长按/连按的退格挤在一批时，要真的删两个字。"""
        tui, _term, events = self.make()
        for event in tui.reader.feed("abcd\x7f\x7f"):
            tui._handle_event(event)
        self.assertEqual(tui.editor.text, "ab")
        self.assertEqual(events, [])

    def test_batched_enter_still_submits(self) -> None:
        tui, _term, events = self.make()
        for event in tui.reader.feed("你好\r\r"):
            tui._handle_event(event)
        self.assertEqual(events, [Submit("你好")])
        self.assertEqual(tui.editor.text, "")

    def test_unmapped_ctrl_key_inserts_nothing(self) -> None:
        tui, _term, events = self.make()
        tui._handle_event(Key("\x16"))   # Ctrl+V：没登记，也不该变成正文
        self.assertEqual(tui.editor.text, "")
        self.assertEqual(events, [])

    def test_message_append_renders_on_screen(self) -> None:
        tui, term, _events = self.make()
        handle = tui.message("assistant")
        handle.append("回答内容")
        handle.end()
        tui.app.render_frame()
        self.assertIn("回答内容", "\n".join(term.screen_lines()))

    def test_notice_and_block_go_to_transcript(self) -> None:
        tui, term, _events = self.make()
        tui.notice("[已导出] 3 条")
        tui.block("第一行\n第二行")
        tui.app.render_frame()
        text = "\n".join(term.screen_lines())
        self.assertIn("[已导出] 3 条", text)
        self.assertIn("第二行", text)

    def test_set_input_prefills_editor(self) -> None:
        tui, term, _events = self.make()
        tui.set_input("原来的提问")
        tui.app.render_frame()
        self.assertEqual(tui.editor.text, "原来的提问")
        self.assertIn("原来的提问", "\n".join(term.screen_lines()))

    def test_wheel_scrolls_transcript(self) -> None:
        tui, _term, _events = self.make()
        for index in range(30):
            tui.block(f"line{index}")
        tui.app.render_frame()
        self.assertTrue(tui.app.follow)
        tui._handle_event(Mouse("wheel", 64, 5, 5))
        self.assertFalse(tui.app.follow)

    def test_pageup_scrolls_a_page(self) -> None:
        tui, _term, _events = self.make(height=12)
        for index in range(60):
            tui.block(f"line{index}")
        tui.app.render_frame()
        page = max(1, tui.app._transcript_height() - 2)
        before = tui.app.top
        tui._handle_event(Key("\x1b[5~"))  # pgup
        self.assertLess(tui.app.top, before)
        self.assertEqual(before - tui.app.top, page)
        tui._handle_event(Key("\x1b[6~"))  # pgdn 回到底部
        self.assertEqual(tui.app.top, before)

    def test_streaming_cursor_visible_before_end(self) -> None:
        tui, term, _events = self.make()
        handle = tui.message("assistant")
        handle.append("半截回答")
        tui.app.render_frame()
        self.assertIn("▍", "\n".join(term.screen_lines()))
        handle.end()
        tui.app.render_frame()
        self.assertNotIn("▍", "\n".join(term.screen_lines()))

    def test_right_click_pastes_from_clipboard(self) -> None:
        from unittest import mock

        tui, _term, _events = self.make()
        with mock.patch.object(adapter, "clipboard") as fake:
            fake.read_text.return_value = "剪贴板内容"
            tui._handle_event(Mouse("press", 2, 5, 5))
        self.assertEqual(tui.editor.text, "剪贴板内容")

    def test_right_click_with_empty_clipboard_flashes(self) -> None:
        from unittest import mock

        tui, _term, _events = self.make()
        with mock.patch.object(adapter, "clipboard") as fake:
            fake.read_text.return_value = None
            tui._handle_event(Mouse("press", 2, 5, 5))
        self.assertEqual(tui.editor.text, "")
        self.assertTrue(tui.app.flash_active())


class ClipboardTests(unittest.TestCase):
    """回归测试：ctypes 签名必须挂在**同一个** DLL 对象上。

    曾经的 bug：`_api()` 每次重新 `WinDLL()`，只靠一个 `_ready` 标志跳过签名设置，
    导致第二次调用时 `GlobalLock.restype` 退回默认的 32 位 `c_int`，64 位指针被截断，
    `wstring_at` access violation（第一次右键正常、第二次右键崩进程）。
    """

    def test_api_objects_are_cached(self) -> None:
        from chatcli.tui import clipboard

        first = clipboard._api()
        second = clipboard._api()
        if first is None:
            self.skipTest("非 Windows，无剪贴板")
        self.assertIs(first, second)
        if first:
            self.assertIs(first[0], second[0])
            self.assertIs(first[1], second[1])

    def test_read_twice_does_not_raise(self) -> None:
        from chatcli.tui import clipboard

        for _ in range(3):
            clipboard.read_text()  # 不关心内容，只关心不崩

    def test_right_click_twice_is_safe(self) -> None:
        tui_term = FakeTerminal(40, 12)
        tui = TuiUI(terminal=tui_term)
        tui_term.start()
        tui._handler = lambda _event: None
        tui._handle_event(Mouse("press", 2, 5, 5))
        tui._handle_event(Mouse("press", 2, 5, 5))
        tui.app.render_frame()


class ScriptedReader:
    """按轮次吐预置事件，替代真 stdin 读线程。"""

    def __init__(self, script: list[list]) -> None:
        self.script = list(script)
        self.read_errors = 0

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def poll(self) -> list:
        return self.script.pop(0) if self.script else []


class SelectionTests(unittest.TestCase):
    def make(self, width: int = 40, height: int = 12):
        term = FakeTerminal(width, height)
        term.start()
        tui = TuiUI(terminal=term)
        tui._handler = lambda _event: None
        for index in range(5):
            tui.block(f"第{index}行内容")
        tui.app.render_frame()
        return tui, term

    # -- 回归：高亮不能改变可见文本 ------------------------------------
    def assert_highlight_preserves_text(self, tui, row: int) -> None:
        from chatcli.tui.text import strip_ansi

        plain_line = strip_ansi(tui.transcript.all_lines(tui.app._body_width())[row])
        shown = strip_ansi(tui.app.screen.lines[row])
        self.assertEqual(shown.rstrip(), plain_line.rstrip())

    def test_highlight_keeps_text_right_of_selection(self) -> None:
        """从双宽字右半开始、往右选：选区右边的字不能消失。"""
        term = FakeTerminal(40, 12)
        term.start()
        tui = TuiUI(terminal=term)
        tui._handler = lambda _event: None
        tui.block("你好世界")
        tui.app.render_frame()
        tui.app.begin_selection(0, 1)   # “你”的右半
        tui.app.update_selection(0, 3)  # “好”的右半
        tui.app.render_frame()
        self.assert_highlight_preserves_text(tui, 0)
        self.assertEqual(strip_text(tui.app.screen.lines[0]), "你好世界")

    def test_highlight_keeps_text_when_dragging_left(self) -> None:
        """从右往左选，经过双宽字：右侧第一个字不能消失。"""
        term = FakeTerminal(40, 12)
        term.start()
        tui = TuiUI(terminal=term)
        tui._handler = lambda _event: None
        tui.block("甲乙丙丁戊")
        tui.app.render_frame()
        tui.app.begin_selection(0, 7)   # “丁”的右半
        tui.app.update_selection(0, 3)  # “乙”的右半
        tui.app.render_frame()
        self.assert_highlight_preserves_text(tui, 0)
        self.assertEqual(strip_text(tui.app.screen.lines[0]), "甲乙丙丁戊")
        self.assertEqual(tui.app.end_selection(), "乙丙丁")

    def test_selection_text_single_line(self) -> None:
        tui, _term = self.make()
        tui.app.begin_selection(0, 0)
        tui.app.update_selection(0, 5)
        self.assertEqual(tui.app.end_selection(), "第0行内")

    def test_selection_text_multi_line(self) -> None:
        tui, _term = self.make()
        tui.app.begin_selection(0, 1)  # 第 1 列落在“第”的右半，重叠语义要求整个字算选中
        tui.app.update_selection(2, 3)
        text = tui.app.end_selection()
        self.assertEqual(text, "第0行内容\n第1行内容\n第2行")

    def test_anchor_on_right_half_of_wide_char_keeps_it(self) -> None:
        tui, _term = self.make()
        tui.app.begin_selection(0, 1)   # “第”占 0-1 列，1 是它的右半
        tui.app.update_selection(0, 7)
        self.assertTrue(tui.app.end_selection().startswith("第"))

    def test_reverse_drag_keeps_leftmost_wide_char(self) -> None:
        tui, _term = self.make()
        tui.app.begin_selection(0, 7)   # 从右往左拖
        tui.app.update_selection(0, 1)
        self.assertTrue(tui.app.end_selection().startswith("第"))

    def test_selection_keeps_cjk_alignment(self) -> None:
        tui, _term = self.make()
        tui.app.begin_selection(0, 2)  # “第”占 0-1 列，从第 2 列起是 “0”
        tui.app.update_selection(0, 2)
        self.assertIsNone(tui.app.end_selection())  # 零宽选区不算选中

    def test_no_zero_width_selection(self) -> None:
        tui, _term = self.make()
        tui.app.begin_selection(1, 4)
        tui.app.update_selection(1, 4)
        self.assertIsNone(tui.app.end_selection())

    def test_selection_is_highlighted_on_screen(self) -> None:
        tui, _term = self.make()
        tui.app.begin_selection(0, 0)
        tui.app.update_selection(0, 3)
        tui.app.render_frame()
        self.assertIn("\x1b[7m", tui.app.screen.lines[0])

    def test_clear_selection_removes_highlight(self) -> None:
        tui, _term = self.make()
        tui.app.begin_selection(0, 0)
        tui.app.update_selection(0, 3)
        tui.app.clear_selection()
        tui.app.render_frame()
        self.assertNotIn("\x1b[7m", tui.app.screen.lines[0])

    def test_selection_spans_scrolled_lines(self) -> None:
        tui, _term = self.make(height=8)
        for index in range(40):
            tui.block(f"extra{index}")
        tui.app.render_frame()
        top = tui.app.top
        tui.app.begin_selection(0, 0)
        tui.app.update_selection(1, 3)
        text = tui.app.end_selection()
        self.assertIsNotNone(text)
        self.assertEqual(len(text.split("\n")), 2)
        self.assertIsNotNone(top)

    def test_scrollbar_drag_scrolls_to_top(self) -> None:
        tui, _term = self.make(height=8)
        for index in range(60):
            tui.block(f"line{index}")
        tui.app.render_frame()
        self.assertTrue(tui.app.follow)
        geometry = tui.app.scrollbar_geometry()
        self.assertIsNotNone(geometry)
        _col, _track_top, _track, thumb_top, _thumb_h = geometry  # type: ignore[misc]
        tui.app.scrollbar_press(thumb_top)   # 按在滑块上
        tui.app.scrollbar_drag(0)            # 拖到最顶
        self.assertEqual(tui.app.top, 0)
        self.assertFalse(tui.app.follow)
        tui.app.scrollbar_release()

    def test_click_track_pages(self) -> None:
        tui, _term = self.make(height=8)
        for index in range(60):
            tui.block(f"line{index}")
        tui.app.render_frame()
        before = tui.app.top
        tui.app.scrollbar_press(0)  # 顶点在滑块上方 → 上翻一页
        self.assertLess(tui.app.top, before)

    def test_release_copies_selection(self) -> None:
        from unittest import mock

        tui, _term = self.make()
        with mock.patch.object(adapter, "clipboard") as fake:
            fake.write_text.return_value = True
            tui._handle_event(Mouse("press", 0, 0, 0))
            tui._handle_event(Mouse("drag", 0, 5, 0))
            tui._handle_event(Mouse("release", 0, 5, 0))
        fake.write_text.assert_called_once()
        self.assertTrue(tui.app.flash_active())
        self.assertIn("已复制", tui.app._flash or "")

    def test_dragging_scrollbar_never_selects_text(self) -> None:
        """回归：拖滑块时指针会离开滚动条列，早先的实现会当它是拖选。"""
        tui, _term = self.make(height=8)
        for index in range(60):
            tui.block(f"line{index}")
        tui.app.render_frame()
        geometry = tui.app.scrollbar_geometry()
        _col, _top, _track, thumb_top, _thumb_h = geometry  # type: ignore[misc]
        width = tui.app.screen.width
        tui._handle_event(Mouse("press", 0, width - 1, thumb_top))
        tui._handle_event(Mouse("drag", 0, width - 5, thumb_top - 2))  # 拖进正文区
        self.assertIsNone(tui.app.sel_anchor)
        tui._handle_event(Mouse("release", 0, width - 5, thumb_top - 2))
        self.assertIsNone(tui.app.selection_text())


class DoubleClickCopyTests(unittest.TestCase):
    """双击只复制被点中那一段的**原文**：不带前缀、不 merge、不裁尾。"""

    def make(self, width: int = 40, height: int = 16):
        term = FakeTerminal(width, height)
        term.start()
        tui = TuiUI(terminal=term)
        tui._handler = lambda _event: None
        tui.message("user", "  用户原文\n\n第二段  ")
        handle = tui.message("assistant")
        handle.append("思考原文\n\n第二段思考", reasoning=True)
        handle.append("回答原文\n\n第二段回答")
        handle.end()
        tui.app.render_frame()
        return tui, term

    # -- 工具 ----------------------------------------------------------
    def line_of(self, tui, needle: str) -> int:
        """含 needle 的那一行的绝对行号。"""
        for index, line in enumerate(tui.transcript.all_lines(tui.app._body_width())):
            if needle in strip_text(line):
                return index
        raise AssertionError(f"转录区里没有 {needle!r}")

    def screen_row(self, tui, needle: str) -> int:
        row = self.line_of(tui, needle) - tui.app.top
        self.assertGreaterEqual(row, 0)
        return row

    def double_click(self, tui, row: int, x: int = 1) -> None:
        """两下在同一行、同一格（间隔为 0，必然在阈值内）。"""
        for _ in range(2):
            tui._handle_event(Mouse("press", 0, x, row))
            tui._handle_event(Mouse("release", 0, x, row))

    # -- 三段各取各的 --------------------------------------------------
    def test_double_click_reasoning_copies_only_reasoning(self) -> None:
        tui, _term = self.make()
        row = self.screen_row(tui, "[思考]")
        with mock.patch.object(adapter, "clipboard") as fake:
            fake.write_text.return_value = True
            self.double_click(tui, row)
        fake.write_text.assert_called_once_with("思考原文\n\n第二段思考")
        self.assertIn("已复制", tui.app._flash or "")

    def test_double_click_answer_copies_only_answer(self) -> None:
        tui, _term = self.make()
        row = self.screen_row(tui, "[回答]")
        with mock.patch.object(adapter, "clipboard") as fake:
            fake.write_text.return_value = True
            self.double_click(tui, row)
        fake.write_text.assert_called_once_with("回答原文\n\n第二段回答")

    def test_double_click_second_line_of_answer_still_copies_answer(self) -> None:
        tui, _term = self.make()
        row = self.screen_row(tui, "第二段回答")
        with mock.patch.object(adapter, "clipboard") as fake:
            fake.write_text.return_value = True
            self.double_click(tui, row)
        fake.write_text.assert_called_once_with("回答原文\n\n第二段回答")

    def test_double_click_user_copies_raw_content(self) -> None:
        """前导空格与连续空行都是原文：复制不改一个字（屏上早就 merge 过了）。"""
        tui, _term = self.make()
        row = self.screen_row(tui, "用户原文")
        with mock.patch.object(adapter, "clipboard") as fake:
            fake.write_text.return_value = True
            self.double_click(tui, row)
        fake.write_text.assert_called_once_with("  用户原文\n\n第二段  ")

    def test_copied_text_has_no_marker(self) -> None:
        tui, _term = self.make()
        for needle in ("[思考]", "[回答]", "用户原文"):
            with mock.patch.object(adapter, "clipboard") as fake:
                fake.write_text.return_value = True
                self.double_click(tui, self.screen_row(tui, needle))
            copied = fake.write_text.call_args[0][0]
            self.assertNotIn("[思考]", copied)
            self.assertNotIn("[回答]", copied)
            self.assertNotIn("你 > ", copied)

    # -- 不该复制的 --------------------------------------------------
    def test_second_click_on_another_line_is_not_a_double_click(self) -> None:
        tui, _term = self.make()
        with mock.patch.object(adapter, "clipboard") as fake:
            tui._handle_event(Mouse("press", 0, 1, self.screen_row(tui, "[思考]")))
            tui._handle_event(Mouse("release", 0, 1, self.screen_row(tui, "[思考]")))
            tui._handle_event(Mouse("press", 0, 1, self.screen_row(tui, "[回答]")))
        fake.write_text.assert_not_called()
        self.assertIsNone(tui.app._flash)

    def test_second_click_after_timeout_is_not_a_double_click(self) -> None:
        tui, _term = self.make()
        row = self.screen_row(tui, "[回答]")
        # 手动把上一次按下挪到阈值之外（不依赖 mock 时钟）
        tui._last_press = (time.monotonic() - adapter.DOUBLE_CLICK_SECONDS - 0.1, tui.app.top + row)
        with mock.patch.object(adapter, "clipboard") as fake:
            tui._handle_event(Mouse("press", 0, 1, row))
        fake.write_text.assert_not_called()

    def test_double_click_on_gap_line_copies_nothing(self) -> None:
        tui, _term = self.make()
        lines = tui.transcript.all_lines(tui.app._body_width())
        row = lines.index("") - tui.app.top
        with mock.patch.object(adapter, "clipboard") as fake:
            self.double_click(tui, row)
        fake.write_text.assert_not_called()
        self.assertIsNone(tui.app._flash)

    def test_double_click_on_notice_line_copies_nothing(self) -> None:
        tui, _term = self.make()
        tui.notice("一行提示")
        tui.app.render_frame()
        with mock.patch.object(adapter, "clipboard") as fake:
            self.double_click(tui, self.screen_row(tui, "一行提示"))
        fake.write_text.assert_not_called()
        self.assertIsNone(tui.app._flash)

    def test_double_click_in_input_area_copies_nothing(self) -> None:
        tui, _term = self.make()
        tui.set_input("输入区的字")
        tui.app.render_frame()
        row = tui.app.transcript_height() + 1
        with mock.patch.object(adapter, "clipboard") as fake:
            self.double_click(tui, row)
        fake.write_text.assert_not_called()
        self.assertIsNone(tui.app._flash)

    def test_double_click_clears_anchor_and_gesture(self) -> None:
        """第一下按下会留下空选区；双击后它得消失，否则后面拖动会“没根”。"""
        tui, _term = self.make()
        with mock.patch.object(adapter, "clipboard") as fake:
            fake.write_text.return_value = True
            self.double_click(tui, self.screen_row(tui, "[回答]"))
        self.assertIsNone(tui.app.sel_anchor)
        self.assertIsNone(tui._gesture)
        self.assertIsNone(tui._last_press)

    def test_drag_without_a_new_press_does_not_select(self) -> None:
        """双击把第二下按吃掉了：紧跟着的拖动不能凭空开一个选区。"""
        tui, _term = self.make()
        row = self.screen_row(tui, "[回答]")
        with mock.patch.object(adapter, "clipboard") as fake:
            fake.write_text.return_value = True
            self.double_click(tui, row)
            tui._handle_event(Mouse("drag", 0, 5, row + 1))
        self.assertIsNone(tui.app.sel_anchor)

    def test_double_click_when_scrolled_maps_the_visible_row(self) -> None:
        """滚上去以后，屏幕行 → 绝对行仍按 `top` 偏移算。"""
        tui, _term = self.make(height=8)
        for index in range(12):
            tui.message("user", f"历史{index}")
        tui.app.render_frame()
        line = self.line_of(tui, "历史8")
        tui.app.scroll_to_line(line)
        tui.app.render_frame()
        self.assertEqual(tui.app.top, line)
        with mock.patch.object(adapter, "clipboard") as fake:
            fake.write_text.return_value = True
            self.double_click(tui, 0)
        fake.write_text.assert_called_once_with("历史8")

    # -- 重放历史 ----------------------------------------------------
    def test_double_click_copies_replayed_answer(self) -> None:
        """恢复出来的历史也要能双击复制（以前整段历史是一个 BlockEntry）。"""
        term = FakeTerminal(40, 20)
        term.start()
        tui = TuiUI(terminal=term)
        tui._handler = lambda _event: None
        session = unsaved_session([
            {
                "type": "message", "id": "1", "parentId": None,
                "message": {"role": "user", "content": "历史提问"},
            },
            {
                "type": "message", "id": "2", "parentId": "1",
                "message": {"role": "assistant", "reasoning": "历史思考", "content": "历史回答"},
            },
        ])
        tui.show_branch(session)
        tui.app.render_frame()
        with mock.patch.object(adapter, "clipboard") as fake:
            fake.write_text.return_value = True
            self.double_click(tui, self.screen_row(tui, "[回答]"))
        fake.write_text.assert_called_once_with("历史回答")

    def test_double_click_on_empty_replayed_answer_flashes(self) -> None:
        """占位文案不是原文：不写剪贴板，但要说一句。"""
        term = FakeTerminal(40, 20)
        term.start()
        tui = TuiUI(terminal=term)
        tui._handler = lambda _event: None
        session = unsaved_session([
            {
                "type": "message", "id": "1", "parentId": None,
                "message": {"role": "assistant", "reasoning": "只思考了", "content": ""},
            },
        ])
        tui.show_branch(session)
        tui.app.render_frame()
        with mock.patch.object(adapter, "clipboard") as fake:
            self.double_click(tui, self.screen_row(tui, "（空，未进入上下文）"))
        fake.write_text.assert_not_called()
        self.assertEqual(tui.app._flash, "该消息没有正文")
    def test_resume_replay_is_copyable(self) -> None:
        """`/resume` 与启动时恢复走 `announce_resumed` → `UI.replay_branch`。"""
        from chatcli.transcript import announce_resumed

        term = FakeTerminal(40, 20)
        term.start()
        tui = TuiUI(terminal=term)
        tui._handler = lambda _event: None
        session = unsaved_session([
            {
                "type": "message", "id": "1", "parentId": None,
                "message": {"role": "user", "content": "历史提问"},
            },
            {
                "type": "message", "id": "2", "parentId": "1",
                "message": {"role": "assistant", "reasoning": "历史思考", "content": "历史回答"},
            },
        ])
        previous = ui.current()
        ui.set_current(tui)
        try:
            with mock.patch.object(ui, "_current", tui):
                announce_resumed(session)
        finally:
            ui.set_current(previous)
        tui.app.render_frame()
        with mock.patch.object(adapter, "clipboard") as fake:
            fake.write_text.return_value = True
            self.double_click(tui, self.screen_row(tui, "[回答]"))
        fake.write_text.assert_called_once_with("历史回答")

    def test_tree_switch_replay_is_copyable(self) -> None:
        """`/tree` 切分支后重放的历史也是条目，不是一整块文本。"""
        term = FakeTerminal(40, 20)
        term.start()
        tui = TuiUI(terminal=term)
        tui._handler = lambda _event: None
        session = unsaved_session([
            {
                "type": "message", "id": "1", "parentId": None,
                "message": {"role": "user", "content": "旧提问"},
            },
            {
                "type": "message", "id": "2", "parentId": "1",
                "message": {"role": "assistant", "reasoning": "", "content": "旧回答"},
            },
        ])
        previous = ui.current()
        ui.set_current(tui)
        try:
            with mock.patch.object(ui, "_current", tui):
                tree._print_switch(session)
        finally:
            ui.set_current(previous)
        tui.app.render_frame()
        with mock.patch.object(adapter, "clipboard") as fake:
            fake.write_text.return_value = True
            self.double_click(tui, self.screen_row(tui, "[回答]"))
        fake.write_text.assert_called_once_with("旧回答")


class ReplayParityTests(unittest.TestCase):
    """重放的两个出口必须同形：plain 的 `branch_text()` 与 TUI 的条目。

    这是 `branch_items()` 拆分的常驻护栏：以后谁改了前缀、空行规则或统计行文案，
    只要两边不同步就立刻红。
    """

    def make_session(self) -> Session:
        return unsaved_session([
            {
                "type": "message", "id": "1", "parentId": None,
                "message": {"role": "user", "content": "第一问\n\n带空行"},
            },
            {
                "type": "message", "id": "2", "parentId": "1",
                "message": {
                    "role": "assistant", "reasoning": "想一想\n\n再想",
                    "content": "第一答\n\n收尾\n", "timings": {"elapsed": 1.2}, "usage": {},
                },
            },
            {"type": "error", "id": "3", "parentId": "2", "message": "网关 500"},
            # 连续两条错误：旧排版之间只隔一个空行
            {"type": "error", "id": "3b", "parentId": "3", "message": "又超时"},
            {
                "type": "message", "id": "4", "parentId": "3b",
                "message": {"role": "assistant", "reasoning": "", "content": "", "status": "t"},
            },
            {
                "type": "message", "id": "5", "parentId": "4",
                "message": {"role": "user", "content": "最后一问"},
            },
            {
                "type": "message", "id": "6", "parentId": "5",
                "message": {"role": "user", "content": "问完就报错"},
            },
            # 错误行紧跟消息：旧排版不前置空行，只后置一个
            {"type": "error", "id": "7", "parentId": "6", "message": "超时"},
        ])

    def entries_lines(self, session: Session, width: int) -> list[str]:
        from chatcli.transcript import branch_items
        from chatcli.tui.transcript import Transcript, replay_entries

        transcript = Transcript()
        for item_entry in replay_entries(branch_items(session) or []).entries:
            transcript.add(item_entry)
        return [strip_text(line) for line in transcript.all_lines(width)]

    def text_lines(self, session: Session, width: int) -> list[str]:
        from chatcli.transcript import branch_text
        from chatcli.tui.text import wrap

        built = branch_text(session)
        assert built is not None
        return [strip_text(line) for line in wrap(built[0], width)]

    def assert_same_layout(self, session: Session, width: int) -> None:
        entries = self.entries_lines(session, width)
        text = self.text_lines(session, width)
        # plain 回放末尾多一个空行（`\n`.join 的副产品），条目不需要它
        while entries and entries[-1] == "":
            entries.pop()
        while text and text[-1] == "":
            text.pop()
        self.assertEqual(entries, text)

    def test_entry_rendering_matches_plain_text(self) -> None:
        session = self.make_session()
        for width in (20, 40, 73):
            with self.subTest(width=width):
                self.assert_same_layout(session, width)

    def test_entry_rendering_matches_plain_text_without_reasoning(self) -> None:
        """`SHOW_REASONING` 关掉时两边也不能分叉（思考段整个消失）。"""
        session = self.make_session()
        previous = config.SHOW_REASONING
        config.SHOW_REASONING = False
        try:
            for width in (20, 40):
                with self.subTest(width=width):
                    self.assert_same_layout(session, width)
        finally:
            config.SHOW_REASONING = previous

    def test_toggling_reasoning_redraws_cached_entries(self) -> None:
        """`/show-reasoning` 靠 `invalidate_all()` 重绘：关时不画，开回来能原地出现。

        条目自身的缓存也必须作废，否则 TUI 里的开关只能影响之后新建的条目。
        """
        from chatcli.transcript import branch_items
        from chatcli.tui.transcript import Transcript, replay_entries

        session = self.make_session()
        transcript = Transcript()
        for item_entry in replay_entries(branch_items(session) or []).entries:
            transcript.add(item_entry)

        def rendered() -> str:
            return "\n".join(strip_text(line) for line in transcript.all_lines(40))

        previous = config.SHOW_REASONING
        config.SHOW_REASONING = False
        try:
            transcript.invalidate_all()
            hidden = rendered()
        finally:
            config.SHOW_REASONING = previous
        self.assertNotIn("[思考]", hidden)
        self.assertNotIn("想一想", hidden)

        transcript.invalidate_all()
        shown = rendered()
        self.assertIn("[思考] 想一想", shown)

    def test_focus_line_matches_plain_text(self) -> None:
        """`/edit` 后的视口定位：条目法算出的行，就是 plain 渲染里那行所在的显示行。

        不能用旧的「`text.split("\\n")[:focus_line]`」当基准：`branch_text` 的每个列表
        元素自身可能带 `\\n`（用户正文里的空行），旧算法在那种消息后面会少数两行。
        """
        from chatcli.transcript import branch_items
        from chatcli.tui.transcript import Transcript, replay_entries

        session = self.make_session()
        width = 30
        view = replay_entries(branch_items(session) or [])
        transcript = Transcript()
        for item_entry in view.entries:
            transcript.add(item_entry)
        plain = self.text_lines(session, width)
        for focus_id, marker in (
            ("1", "你 > 第一问"),
            ("2", "[回答] 第一答"),
            ("5", "你 > 最后一问"),
        ):
            with self.subTest(focus=focus_id):
                expected = next(index for index, line in enumerate(plain) if marker in line)
                entry, part = view.anchors[focus_id]
                self.assertEqual(transcript.line_of_part(entry, part, width), expected)

    def test_show_branch_focuses_multiline_answer_to_top(self) -> None:
        """回归：旧的行号算法在「正文自带空行」的消息之后会少算行，把视口放高两行。"""
        term = FakeTerminal(40, 10)
        term.start()
        tui = TuiUI(terminal=term)
        tui._handler = lambda _event: None
        tui.show_branch(self.make_session(), focus_id="2")
        tui.app.render_frame()
        window = tui.transcript.window(tui.app._body_width(), tui.app.top, 1)
        self.assertIn("[回答] 第一答", strip_text(window[0]))


class ScrollAndDockTests(unittest.TestCase):
    def make(self, width: int = 40, height: int = 12):
        term = FakeTerminal(width, height)
        term.start()
        tui = TuiUI(terminal=term)
        tui._handler = lambda _event: None
        return tui, term

    def test_mouse_move_over_scrollbar_activates_thumb(self) -> None:
        tui, _term = self.make(height=8)
        for index in range(30):
            tui.block(f"line{index}")
        tui.app.render_frame()
        geometry = tui.app.scrollbar_geometry()
        self.assertIsNotNone(geometry)
        column, _top, _track, thumb_top, _thumb_h = geometry  # type: ignore[misc]

        tui._handle_event(Mouse("move", 3, column, thumb_top))
        tui.app.render_frame()
        self.assertTrue(tui.app.scrollbar_hover)
        self.assertEqual(strip_text(tui.app._scrollbar_chars[thumb_top]), "█")

        tui._handle_event(Mouse("move", 3, column - 1, thumb_top))
        tui.app.render_frame()
        self.assertFalse(tui.app.scrollbar_hover)
        self.assertEqual(strip_text(tui.app._scrollbar_chars[thumb_top]), "┃")

    def test_dragging_scrollbar_keeps_thumb_active(self) -> None:
        tui, _term = self.make(height=8)
        for index in range(30):
            tui.block(f"line{index}")
        tui.app.render_frame()
        geometry = tui.app.scrollbar_geometry()
        self.assertIsNotNone(geometry)
        column, _top, _track, thumb_top, _thumb_h = geometry  # type: ignore[misc]

        tui._handle_event(Mouse("press", 0, column, thumb_top))
        tui._handle_event(Mouse("drag", 0, column - 5, thumb_top - 2))
        tui.app.render_frame()
        self.assertTrue(tui.app.scrollbar_hover)

        tui._handle_event(Mouse("release", 0, column - 5, thumb_top - 2))
        tui.app.render_frame()
        self.assertFalse(tui.app.scrollbar_hover)

    def test_clicking_jump_label_scrolls_to_bottom(self) -> None:
        tui, _term = self.make(height=8)
        for index in range(30):
            tui.block(f"line{index}")
        tui.app.render_frame()
        tui.app.scroll_to_top()
        tui.app.render_frame()
        self.assertFalse(tui.app.follow)
        rect = tui.app._jump_rect
        self.assertIsNotNone(rect)
        row, start, end = rect  # type: ignore[misc]
        tui._handle_event(Mouse("press", 0, (start + end) // 2, row))
        self.assertTrue(tui.app.follow)

    def test_clicking_elsewhere_in_transcript_still_selects(self) -> None:
        tui, _term = self.make(height=8)
        for index in range(30):
            tui.block(f"line{index}")
        tui.app.render_frame()
        tui.app.scroll_to_top()
        tui.app.render_frame()
        rect = tui.app._jump_rect
        row, _start, _end = rect  # type: ignore[misc]
        tui._handle_event(Mouse("press", 0, 0, row))
        self.assertIsNotNone(tui.app.sel_anchor)

    def test_selection_inside_input_area_copies_text(self) -> None:
        from unittest import mock

        tui, _term = self.make()
        tui.set_input("输入区的文字")
        tui.app.render_frame()
        transcript_h = tui.app.transcript_height()
        content_row = transcript_h + 1  # dock 第一行（第 0 行）是上边框
        with mock.patch.object(adapter, "clipboard") as fake:
            fake.write_text.return_value = True
            # 输入区没有 "> " 前缀，只有 1 列内边距：第 1 列就是“输”
            tui._handle_event(Mouse("press", 0, 1, content_row))
            tui._handle_event(Mouse("drag", 0, 6, content_row))
            tui._handle_event(Mouse("release", 0, 6, content_row))
        fake.write_text.assert_called_once()
        copied = fake.write_text.call_args[0][0]
        self.assertEqual(copied, "输入区")
        self.assertNotIn("─", copied)

    def test_status_line_is_not_selectable(self) -> None:
        """屏幕最后一行是状态行，按下去不能开选区（也不能把光标落到输入区之外）。"""
        tui, _term = self.make()
        tui.set_input("字")
        tui.app.render_frame()
        tui._handle_event(Mouse("press", 0, 1, tui.app.screen.height - 1))
        self.assertIsNone(tui.app.sel_anchor)
        self.assertIsNone(tui._gesture)

    def test_dock_selection_does_not_need_scrolling(self) -> None:
        tui, _term = self.make()
        tui.set_input("一行字")
        tui.app.render_frame()
        transcript_h = tui.app.transcript_height()
        tui.app.begin_selection(1, 1, area="dock")
        tui.app.update_selection(1, 5, in_transcript=False)
        self.assertEqual(tui.app.sel_drag_edge, 0)
        self.assertIn("行", tui.app.selection_text() or "")
        self.assertEqual(transcript_h, tui.app.transcript_height())

    def test_branch_switch_replays_transcript(self) -> None:
        """切分支后转录区要重建，否则屏幕上还留着旧分支的消息。"""
        from unittest import mock

        from chatcli import tree as tree_module
        from chatcli import ui as ui_module

        tui, term = self.make()
        session = unsaved_session([
            {
                "type": "message", "id": "1", "parentId": None,
                "message": {"role": "user", "content": "第一句"},
            },
            {
                "type": "message", "id": "2", "parentId": "1",
                "message": {"role": "assistant", "content": "回答一"},
            },
        ])
        tui.block("上一分支的残留")
        tui.app.render_frame()
        previous = ui_module.current()
        ui_module.set_current(tui)
        try:
            with mock.patch.object(ui_module, "_current", tui):
                tree_module._print_switch(session)
        finally:
            ui_module.set_current(previous)
        tui.app.render_frame()
        screen = "\n".join(term.screen_lines())
        self.assertNotIn("上一分支的残留", screen)
        self.assertIn("你 > 第一句", screen)

    def test_clear_transcript_rebuilds_area(self) -> None:
        tui, term = self.make()
        tui.block("旧内容")
        tui.app.render_frame()
        self.assertIn("旧内容", "\n".join(term.screen_lines()))
        self.assertTrue(tui.clear_transcript())
        tui.app.render_frame()
        self.assertNotIn("旧内容", "\n".join(term.screen_lines()))

    def test_new_command_clears_transcript(self) -> None:
        """回归：/new /clone /resume 要从“追加重放”变成“清空重建”。"""
        from unittest import mock

        from chatcli import ui as ui_module
        from chatcli.commands import ChatState, dispatch
        from chatcli.sessions import Session

        tui, term = self.make()
        tui.block("旧会话的内容")
        tui.app.render_frame()
        state = ChatState(Session.create("提示词", model_preset="test.json", thinking=True))
        previous = ui_module.current()
        ui_module.set_current(tui)
        try:
            with mock.patch.object(ui_module, "_current", tui):
                dispatch(state, "/new", "")
        finally:
            ui_module.set_current(previous)
        tui.app.render_frame()
        self.assertNotIn("旧会话的内容", "\n".join(term.screen_lines()))

    def test_clone_command_replays_the_cloned_branch(self) -> None:
        """回归：/clone 清空转录区后要把克隆出的整条分支重放回来，且摘要不能落在视口外。"""
        from unittest import mock

        from chatcli import ui as ui_module
        from chatcli.commands import ChatState, dispatch

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        saved_dir = config.SESSIONS_DIR
        config.SESSIONS_DIR = Path(tmp.name)
        self.addCleanup(setattr, config, "SESSIONS_DIR", saved_dir)

        # 12 轮对话远超一屏：先打摘要再重放的话，那一行会被重放顶出屏幕
        entries: list[dict] = []
        parent = None
        for index in range(1, 13):
            user_id = str(len(entries) + 1)
            entries.append({
                "type": "message", "id": user_id, "parentId": parent,
                "message": {"role": "user", "content": f"第{index}句"},
            })
            answer_id = str(len(entries) + 1)
            entries.append({
                "type": "message", "id": answer_id, "parentId": user_id,
                "message": {"role": "assistant", "content": f"回答{index}"},
            })
            parent = answer_id

        tui, term = self.make(width=60, height=12)
        tui.block("旧会话的内容")
        tui.app.render_frame()
        state = ChatState(unsaved_session(entries))
        previous = ui_module.current()
        ui_module.set_current(tui)
        try:
            with mock.patch.object(ui_module, "_current", tui):
                dispatch(state, "/clone", "")
        finally:
            ui_module.set_current(previous)
        tui.app.render_frame()
        screen = "\n".join(term.screen_lines())
        self.assertNotIn("旧会话的内容", screen)
        # 历史正文必须重放：长分支滚到底，末尾那条在视口里
        self.assertIn("回答12", screen)
        self.assertNotIn("第1句", screen)
        # 摘要必须留在视口内（所以它要接在重放后面，而不是先打再被顶出去）
        self.assertIn("[已克隆]", screen)

    def test_set_prompt_keeps_transcript(self) -> None:
        """`/set-prompt` 只追加 notice：整棵会话被复制，屏幕上的历史仍然有效。"""
        from unittest import mock

        from chatcli import ui as ui_module
        from chatcli.commands import ChatState, dispatch
        from chatcli.sessions import Session

        old_prompt_file = config.SYSTEM_PROMPT_FILE
        self.addCleanup(setattr, config, "SYSTEM_PROMPT_FILE", old_prompt_file)
        old_prompts_dir = config.PROMPTS_DIR
        self.addCleanup(setattr, config, "PROMPTS_DIR", old_prompts_dir)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config.PROMPTS_DIR = Path(tmp.name)
        (config.PROMPTS_DIR / "new-prompt.md").write_text("新的提示词", encoding="utf-8")

        tui, term = self.make(width=60, height=14)
        tui.block("旧会话的内容")
        tui.app.render_frame()
        state = ChatState(Session.create("提示词", model_preset="test.json", thinking=True))
        previous = ui_module.current()
        ui_module.set_current(tui)
        try:
            with mock.patch.object(ui_module, "_current", tui):
                dispatch(state, "/set-prompt", "new-prompt")
        finally:
            ui_module.set_current(previous)
        tui.app.render_frame()
        screen = "\n".join(term.screen_lines())
        self.assertIn("旧会话的内容", screen)
        self.assertIn("[已更换提示词]", screen)
        self.assertEqual(state.session.system_prompt, "新的提示词")


class TreeUserPreviewTests(unittest.TestCase):
    """选中 user：界面预览到它的父节点，原文进输入区，且不写 leaf 记录。"""

    def make_session(self) -> Session:
        return unsaved_session([
            {
                "type": "message", "id": "1", "parentId": None,
                "message": {"role": "user", "content": "第一问"},
            },
            {
                "type": "message", "id": "2", "parentId": "1",
                "message": {"role": "assistant", "content": "回答一"},
            },
            {
                "type": "message", "id": "3", "parentId": "2",
                "message": {"role": "user", "content": "第二问"},
            },
            {
                "type": "message", "id": "4", "parentId": "3",
                "message": {"role": "assistant", "content": "回答二"},
            },
        ])

    def test_user_selection_previews_parent_and_keeps_input(self) -> None:
        term = FakeTerminal(60, 16)
        term.start()
        tui = TuiUI(terminal=term)
        tui._handler = lambda _event: None
        session = self.make_session()
        tui.block("上一分支的残留")
        tui.app.render_frame()

        previous = ui.current()
        ui.set_current(tui)
        try:
            parent = tree._apply_selection(session, "3")
        finally:
            ui.set_current(previous)
        tui.app.render_frame()

        self.assertEqual(parent, "2")
        self.assertEqual(session.leaf, "2")
        self.assertIsNone(session.path)  # preview_leaf 不落盘
        self.assertEqual(tui.editor.text, "第二问")

        transcript = "\n".join(tui.transcript.all_lines(tui.app._body_width()))
        self.assertNotIn("上一分支的残留", transcript)
        self.assertIn("你 > 第一问", transcript)
        self.assertIn("[回答] 回答一", transcript)
        self.assertNotIn("第二问", transcript)
        self.assertNotIn("[重发]", transcript)
        self.assertNotIn("[已定位]", transcript)


class HeaderLayoutTests(unittest.TestCase):
    def test_hint_follows_the_title_line_at_the_top(self) -> None:
        """标题 + 操作提示属于顶部进场信息，不能跑到历史回放后面；
        具体配置只在下面的会话摘要里出现一次，不占顶部。"""
        term = FakeTerminal(80, 24)
        term.start()
        tui = TuiUI(terminal=term)
        session = unsaved_session([
            {
                "type": "message", "id": "1", "parentId": None,
                "message": {"role": "user", "content": "第一句"},
            },
            {
                "type": "message", "id": "2", "parentId": "1",
                "message": {"role": "assistant", "content": "回答一"},
            },
        ])
        previous = ui.current()
        ui.set_current(tui)
        try:
            entry.print_header(session, False)
        finally:
            ui.set_current(previous)

        lines = [strip_text(line) for line in tui.transcript.all_lines(80)]
        self.assertEqual(lines[0], "流式对话 CLI")
        self.assertNotIn("deepseek-flash", "\n".join(lines[:3]))
        self.assertIn("输入内容回车发送", lines[1])
        self.assertIn("输入内容回车发送", lines[1])
        self.assertIn("历史记录", "\n".join(lines[2:]))
        self.assertNotIn("输入内容回车发送", "\n".join(lines[2:]))


class PanelTests(unittest.TestCase):
    def make(self, width: int = 50, height: int = 16):
        term = FakeTerminal(width, height)
        tui = TuiUI(terminal=term)
        term.start()
        tui._handler = lambda _event: None
        return tui, term

    def test_enter_returns_selected_key(self) -> None:
        tui, _term = self.make()
        tui.reader = ScriptedReader([[Key("\x1b[B")], [Key("\r")]])
        result = tui.choose("标题", [("1", "第一行"), ("2", "第二行")], "选择 > ")
        self.assertEqual(result, "2")

    def test_esc_cancels(self) -> None:
        tui, _term = self.make()
        tui.reader = ScriptedReader([[Key("\x1b")]])
        result = tui.choose("标题", [("1", "第一行")], "选择 > ")
        self.assertIsNone(result)

    def test_choose_opens_on_the_initial_key(self) -> None:
        tui, _term = self.make(width=60, height=20)
        rows = [(str(index), f"node{index}") for index in range(50)]
        tui.reader = ScriptedReader([[Key("\r")]])
        result = tui.choose("标题", rows, "选择 > ", initial_key="30")
        self.assertEqual(result, "30")

    def test_panel_centers_the_initial_key(self) -> None:
        from chatcli.tui.panel import Panel

        rows = [(str(index), f"row{index}") for index in range(100)]
        panel = Panel("标题", rows, "提示", initial_key="50")
        lines = panel.render(60, 30)
        visible = panel.size(60, 30)[1] - 4

        self.assertEqual(panel.selected, 50)
        self.assertEqual(panel.scroll, 50 - (visible - 1) // 2)
        self.assertIn("row50", "\n".join(lines))

    def test_panel_initial_key_near_the_top_stays_at_the_top(self) -> None:
        from chatcli.tui.panel import Panel

        rows = [(str(index), f"row{index}") for index in range(100)]
        panel = Panel("标题", rows, "提示", initial_key="3")
        panel.render(60, 30)
        self.assertEqual(panel.scroll, 0)

    def test_panel_initial_key_near_the_bottom_clamps_to_the_last_page(self) -> None:
        from chatcli.tui.panel import Panel

        rows = [(str(index), f"row{index}") for index in range(100)]
        panel = Panel("标题", rows, "提示", initial_key="99")
        panel.render(60, 30)
        visible = panel.size(60, 30)[1] - 4
        self.assertEqual(panel.scroll, len(rows) - visible)

    def test_panel_unknown_initial_key_falls_back_to_the_top(self) -> None:
        from chatcli.tui.panel import Panel

        rows = [(str(index), f"row{index}") for index in range(100)]
        panel = Panel("标题", rows, "提示", initial_key="nope")
        panel.render(60, 30)
        self.assertEqual(panel.selected, 0)
        self.assertEqual(panel.scroll, 0)

    def test_extra_key_returns_sentinel(self) -> None:
        tui, _term = self.make()
        tui.reader = ScriptedReader([[Key("u")]])
        result = tui.choose("标题", [("1", "第一行")], "选择 > ", {"u": "__toggle__"})
        self.assertEqual(result, "__toggle__")

    def test_panel_is_drawn_over_screen(self) -> None:
        tui, term = self.make()
        tui.block("背景内容")
        tui.reader = ScriptedReader([[Key("\r")]])
        tui.choose("会话树 · 3 个分支", [("1", "● [1] user 第一句")], "选择 > ")
        # 浮层在 choose() 的嵌套循环里就画过了，最后一帧仍停留在屏幕上
        screen = "\n".join(term.screen_lines())
        self.assertIn("会话树", screen)
        self.assertIn("[1] user 第一句", screen)
        self.assertIn("┌", screen)

    def test_panel_closes_and_screen_restores(self) -> None:
        tui, term = self.make()
        tui.block("背景内容")
        tui.reader = ScriptedReader([[Key("\r")]])
        tui.choose("标题", [("1", "一行")], "选择 > ")
        tui.app.render_frame()
        self.assertNotIn("┌", "\n".join(term.screen_lines()))

    def test_panel_never_covers_the_input_area(self) -> None:
        """小终端 + 长树时，浮层不能压到状态行与输入区（那会把上下横线吃掉）。"""
        tui, term = self.make(width=40, height=12)
        rows = [(str(index), f"node{index}") for index in range(10)]
        tui.reader = ScriptedReader([[Key("\x1b[B")], [Key("\r")]])
        panel = __import__("chatcli.tui.panel", fromlist=["Panel"]).Panel("标题", rows, "提示")
        composed = panel.composite(tui.app.screen.lines, 40, tui.app.transcript_height())
        transcript_h = tui.app.transcript_height()
        for index in range(transcript_h, len(composed)):
            self.assertNotIn("┌", composed[index])
            self.assertNotIn("└", composed[index])

    def test_panel_text_is_not_dimmed_by_background(self) -> None:
        """回归：背景行是 DIM 提示时，属性曾漏进浮窗，浮窗里的字变深色。"""
        from chatcli.tui.panel import Panel
        from chatcli.tui.text import strip_ansi

        dim = "\x1b[2m[提示] 很长很长很长很长很长很长很长很长很长很长很长很长很长\x1b[0m"
        screen = [""] * 10
        for row in (3, 4, 5):
            screen[row] = dim
        panel = Panel("会话树", [("1", "● [1] user 第一句")], "提示")
        composed = panel.composite(screen, 60, 10)

        # 浮窗的字符之前必须有一个 RESET，且浮窗自己的文本里不能带 DIM
        for row in range(3, 6):
            line = composed[row]
            if "┌" in line:
                head, inner = line.split("┌", 1)[0], line.split("┌", 1)[1].split("┐", 1)[0]
            elif "└" in line:
                head, inner = line.split("└", 1)[0], line.split("└", 1)[1].split("┘", 1)[0]
            else:
                head = line.split("│", 1)[0]
                inner = line.split("│", 1)[1].rsplit("│", 1)[0]
            self.assertTrue(head.endswith("\x1b[0m"), (row, repr(head)))
            self.assertNotIn("\x1b[2m", inner, (row, repr(inner)))
        # 内容不能被吃空
        self.assertIn("会话树", strip_ansi(composed[3]))
        self.assertIn("● [1] user 第一句", strip_ansi(composed[4]))

    def test_panel_restores_background_style_to_the_right(self) -> None:
        """浮窗右侧的背景文字应该保留原本的样式。"""
        from chatcli.tui.panel import Panel

        wide = "\x1b[36m" + "青" * 60 + "\x1b[0m"
        panel = Panel("标题", [("1", "x")], "提示")
        composed = panel.composite([wide] * 10, 60, 10)
        row = composed[4]
        # 行尾残留的背景文字前应重新贴上青色
        self.assertIn("\x1b[36m", row.split("┐")[-1] or row)

    def test_border_labels_are_padded_with_a_space_on_both_sides(self) -> None:
        """标题/脚栏两侧各留一格空格，空格之外是填充；页码与转角隔一格填充。"""
        from chatcli.tui.panel import Panel
        from chatcli.tui.text import visible_width

        panel = Panel("会话树", [("1", "一行"), ("2", "两行")], "提示")
        width, _height = panel.size(40, 10)
        lines = panel.render(40, 10)
        top, bottom = lines[0], lines[-1]
        self.assertTrue(top.startswith("┌─ 会话树 "), top)
        self.assertEqual(visible_width(top), width)
        self.assertTrue(bottom.startswith("└─ ↑↓ Enter Esc "), bottom)
        self.assertTrue(bottom.endswith(" 1/2 ─┘"), bottom)
        self.assertEqual(visible_width(bottom), width)
        # 标签两侧的空格不能变成破洞（空格旁边必须还有填充）
        self.assertNotIn("┌  会话树", top)
        self.assertNotIn("1/2─┘", bottom)

    def test_hint_replaces_the_plain_prompt_in_the_footer(self) -> None:
        """浮层不能输编号，脚栏用调用方给的键位提示，而不是 plain 的输入提示。"""
        from chatcli.tui.panel import Panel

        panel = Panel("会话树", [("1", "一行")], "输入编号切换，u 只看 user，回车取消 > ", hint="u 只看 user")
        footer = panel.render(60, 10)[-1]
        self.assertIn("u 只看 user", footer)
        self.assertNotIn("输入编号切换", footer)
        # 不传 hint 时退回老行为（给 /resume 之类没特别指定的调用方）
        legacy = Panel("标题", [("1", "一行")], "选择 > ").render(60, 10)[-1]
        self.assertIn("选择", legacy)

    def test_panel_right_edge_hides_the_half_wide_char_without_shifting(self) -> None:
        """回归：右边界切在双宽字中间时，后面的背景文本曾整体左移 1 列。

        80 列、浮层宽 76、居中 left=2 → 右边界在列 78。背景 `"a" + "中"*39 + "X"`
        里最后一个 `中` 占 77-78，`X` 在 79 列。严格切片会把 `中` 整字丢掉，
        于是 `X` 跑到 78 列，行宽只剩 79。
        """
        from chatcli.tui.panel import Panel
        from chatcli.tui.text import slice_columns, strip_ansi, visible_width

        panel = Panel("标题", [("1", "一行"), ("2", "两行")], "提示", hint="h")
        base = "a" + "中" * 39 + "X"
        self.assertEqual(visible_width(base), 80)
        composed = panel.composite([base] * 8, 80, 8)
        row = composed[4]

        self.assertEqual(visible_width(strip_ansi(row)), 80)
        self.assertEqual(strip_ansi(slice_columns(row, 78, 1)), " ")   # 被遮住的半个字变空格
        self.assertEqual(strip_ansi(slice_columns(row, 79, 1)), "X")   # 后面的文字仍在原列

    def test_panel_right_edge_keeps_a_char_that_starts_on_the_boundary(self) -> None:
        """边界正好落在一个字的新起点时，这个字要完整保留（别修过头）。"""
        from chatcli.tui.panel import Panel
        from chatcli.tui.text import slice_columns, strip_ansi, visible_width

        panel = Panel("标题", [("1", "一行"), ("2", "两行")], "提示", hint="h")
        base = "ab" + "中" * 39
        composed = panel.composite([base] * 8, 80, 8)
        row = composed[4]
        self.assertEqual(visible_width(strip_ansi(row)), 80)
        self.assertEqual(strip_ansi(slice_columns(row, 78, 2)), "中")

    def test_highlight_covers_whole_row_even_with_inline_colors(self) -> None:
        """树行里夹着 `\\x1b[0m` 会把反显一起复位，必须先剥色再反显。"""
        from chatcli.tui.panel import Panel

        colored = "\x1b[2m├─ \x1b[0m\x1b[36m● [3] user 追问\x1b[0m"
        panel = Panel("标题", [("3", colored), ("4", "另一行")], "提示")
        lines = panel.render(40, 10)
        row = lines[1]
        self.assertTrue(row.startswith("│" + "\x1b[7m"), row)
        start = row.index("\x1b[7m")
        end = row.index("\x1b[27m")
        inner = row[start + len("\x1b[7m") : end]
        self.assertNotIn("\x1b[0m", inner)
        self.assertIn("● [3] user 追问", inner)
        self.assertIn("├─", inner)


if __name__ == "__main__":
    unittest.main()

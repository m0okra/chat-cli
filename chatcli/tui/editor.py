# -*- coding: utf-8 -*-
"""输入区：多行编辑器（T2 档）。

能力清单（与 docs/tui-design.md 的 T2 一致）：

- 多行，最大可视高度 `min(10, 终端行数×30%)`，超出内部滚动，上下边框显示 `↑ N more`
- 宽度感知硬折行（按显示列，CJK 算 2 列），光标位置由列号反推
- 上下两条 `─` 边框
- 光标用**反显假光标**画出（不依赖硬件光标，终端里不会闪）
- 大粘贴（>10 行或 >1000 字）折叠成 `[paste #1 +50 lines]`，提交时展开
- 会话内历史（↑/↓，多行时光标优先移动，到首/末行才翻历史）
- `/` 命令补全（Tab 依次循环候选，其余按键重置循环）
- Emacs 最小集：Ctrl+A/E/U/K/W、Ctrl+←/→ 按词移动、Ctrl+J / Alt+Enter 换行
- 上边框的活动指示（`── ⠋ 思考中 ────`）：阶段在 `activity.py`，这里只管排版

**刻意不做**：undo/redo、kill-ring、双击选词、`@` 文件补全、语法高亮。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Callable

from .. import console
from .activity import Activity
from .input import classify
from .text import char_width, visible_width

CURSOR_ON = "\x1b[7m"
CURSOR_OFF = "\x1b[27m"
PASTE_MARKER = re.compile(r"\[paste #(\d+)(?: \+\d+ lines| \d+ chars)?\]")
LARGE_PASTE_LINES = 10
LARGE_PASTE_CHARS = 1000
MAX_VISIBLE_LINES = 10


def _overflow_label(text: str) -> str:
    """`↑ N more` 标签：沿用 `console.colorize`（非 tty 下原样返回，测试只看字符）。"""
    return console.colorize(text, console.CYAN) if text else ""


@dataclass
class Completion:
    name: str
    description: str = ""


class Editor:
    def __init__(
        self,
        commands: list[Completion] | None = None,
        rows_provider=None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.lines: list[str] = [""]
        self.row = 0
        self.col = 0
        self.history: list[str] = []
        self._history_index: int | None = None
        self._draft = ""
        self.pastes: dict[int, str] = {}
        self.paste_counter = 0
        self.commands = commands or []
        self._rows_provider = rows_provider or (lambda: 24)
        self._completing = False
        self._complete_prefix: str | None = None
        self._cycle = 0
        self._scroll = 0
        self.max_visible = 6
        self._last_cursor = (0, 0)
        self.editing = False
        self.completion_enabled = True
        # 本轮生成的活动指示；None = 空闲。由 `TuiUI` 建/清、推进阶段，这里只负责画。
        self._clock: Callable[[], float] = clock or time.monotonic
        self.activity: Activity | None = None

    # -- 文本 ----------------------------------------------------------
    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    def set_text(self, text: str) -> None:
        self.lines = text.split("\n") if text else [""]
        self.row = len(self.lines) - 1
        self.col = len(self.lines[-1])
        self._history_index = None
        self._completing = False

    def clear(self) -> None:
        self.lines = [""]
        self.row = 0
        self.col = 0
        self._completing = False

    def set_editing(self, editing: bool) -> None:
        """编辑模式只影响边框颜色，不改写内容；提交/取消由上层决定。"""
        self.editing = editing

    def set_completion_enabled(self, enabled: bool) -> None:
        """编辑模式下关掉 `/` 补全，避免 Tab 把正在改的正文替换掉。"""
        self.completion_enabled = enabled
        if not enabled:
            self._completing = False
            self._complete_prefix = None

    # -- 活动指示 ------------------------------------------------------
    def start_activity(self) -> None:
        """开一轮的指示（`TuiUI.set_busy(True)` 调）。时钟与编辑器共用一份。"""
        self.activity = Activity(clock=self._clock)

    def stop_activity(self) -> None:
        self.activity = None

    def advance_activity(self, reasoning: bool) -> None:
        """刚到一个 chunk：推进阶段（只进不退的规则在 `Activity.advance` 里）。"""
        if self.activity is not None:
            self.activity.advance(reasoning)

    def animation_frame(self) -> int | None:
        """当前转圈帧号；没有活动指示时 None。

        `App` 靠它判断"这一帧画出来会不会变"：帧号变了才重绘。所以 App 里不需要
        再重复 80ms 这个常数，也不会出现"重绘了但字形没变"的浪费。
        """
        if self.activity is None:
            return None
        return self.activity.frame_index(self._clock())

    def submit_text(self) -> str:
        """取出并展开粘贴标记后的完整文本。"""
        text = self.text

        def expand(match: re.Match[str]) -> str:
            return self.pastes.get(int(match.group(1)), match.group(0))

        return PASTE_MARKER.sub(expand, text)

    # -- 键盘 ----------------------------------------------------------
    def handle(self, data: str) -> str | None:
        """返回 "submit" / "changed" / None（未处理，交给上层）。"""
        name = classify(data)

        if name in {"tab", "shift+tab"} and not self.completion_enabled:
            return None

        if name == "text":
            self._insert(data)
            self._completing = False
            return "changed"

        handler = {
            "enter": self._submit,
            "ctrl+j": self._newline,
            "alt+enter": self._newline,
            "shift+enter": self._newline,
            "backspace": self._backspace,
            "delete": self._delete_forward,
            "left": lambda: self._move_col(-1),
            "right": lambda: self._move_col(1),
            "up": lambda: self._move_row(-1),
            "down": lambda: self._move_row(1),
            "home": self._line_start,
            "end": self._line_end,
            "ctrl+a": self._line_start,
            "ctrl+e": self._line_end,
            "ctrl+left": lambda: self._move_word(-1),
            "ctrl+right": lambda: self._move_word(1),
            "ctrl+u": self._delete_to_start,
            "ctrl+k": self._delete_to_end,
            "ctrl+w": self._delete_word_back,
            "ctrl+d": self._delete_forward,
            "tab": self._complete,
            "shift+tab": self._complete_back,
        }.get(name)

        if handler is None:
            return None
        result = handler()
        if name not in {"tab", "shift+tab"}:
            self._completing = False
        return result or "changed"

    # -- 编辑操作 ------------------------------------------------------
    def _insert(self, text: str) -> None:
        line = self.lines[self.row]
        self.lines[self.row] = line[: self.col] + text + line[self.col :]
        self.col += len(text)

    def _newline(self) -> None:
        line = self.lines[self.row]
        self.lines[self.row] = line[: self.col]
        self.lines.insert(self.row + 1, line[self.col :])
        self.row += 1
        self.col = 0

    def _submit(self) -> str:
        return "submit"

    def _backspace(self) -> str:
        if self.col > 0:
            line = self.lines[self.row]
            self.lines[self.row] = line[: self.col - 1] + line[self.col :]
            self.col -= 1
        elif self.row > 0:
            previous = self.lines[self.row - 1]
            self.col = len(previous)
            self.lines[self.row - 1] = previous + self.lines[self.row]
            del self.lines[self.row]
            self.row -= 1
        return "changed"

    def _delete_forward(self) -> str:
        line = self.lines[self.row]
        if self.col < len(line):
            self.lines[self.row] = line[: self.col] + line[self.col + 1 :]
        elif self.row + 1 < len(self.lines):
            self.lines[self.row] = line + self.lines[self.row + 1]
            del self.lines[self.row + 1]
        return "changed"

    def _line_start(self) -> str:
        self.col = 0
        return "changed"

    def _line_end(self) -> str:
        self.col = len(self.lines[self.row])
        return "changed"

    def _delete_to_start(self) -> str:
        line = self.lines[self.row]
        self.lines[self.row] = line[self.col :]
        self.col = 0
        return "changed"

    def _delete_to_end(self) -> str:
        self.lines[self.row] = self.lines[self.row][: self.col]
        return "changed"

    def _delete_word_back(self) -> str:
        line = self.lines[self.row]
        if self.col == 0:
            return self._backspace()
        index = self.col
        while index > 0 and line[index - 1] == " ":
            index -= 1
        while index > 0 and line[index - 1] != " ":
            index -= 1
        self.lines[self.row] = line[:index] + line[self.col :]
        self.col = index
        return "changed"

    def _move_col(self, delta: int) -> str:
        if delta < 0 and self.col > 0:
            self.col -= 1
        elif delta > 0 and self.col < len(self.lines[self.row]):
            self.col += 1
        return "changed"

    def _move_row(self, delta: int) -> str:
        if delta < 0 and self.row == 0:
            self._history_previous()
            return "changed"
        if delta > 0 and self.row == len(self.lines) - 1:
            self._history_next()
            return "changed"
        self.row = max(0, min(len(self.lines) - 1, self.row + delta))
        self.col = min(self.col, len(self.lines[self.row]))
        return "changed"

    def _move_word(self, direction: int) -> str:
        line = self.lines[self.row]
        index = self.col
        if direction < 0:
            while index > 0 and line[index - 1] == " ":
                index -= 1
            while index > 0 and line[index - 1] != " ":
                index -= 1
        else:
            while index < len(line) and line[index] != " ":
                index += 1
            while index < len(line) and line[index] == " ":
                index += 1
        self.col = index
        return "changed"

    # -- 历史 ----------------------------------------------------------
    def _history_previous(self) -> None:
        if not self.history:
            return
        if self._history_index is None:
            self._draft = self.text
            self._history_index = len(self.history) - 1
        elif self._history_index > 0:
            self._history_index -= 1
        self._load_history()

    def _history_next(self) -> None:
        if self._history_index is None:
            return
        if self._history_index < len(self.history) - 1:
            self._history_index += 1
            self._load_history()
        else:
            self._history_index = None
            draft, self._draft = self._draft, ""
            self.set_text(draft)

    def _load_history(self) -> None:
        if self._history_index is None:
            return
        index = self._history_index
        self.set_text(self.history[index])
        self._history_index = index

    def remember(self, text: str) -> None:
        """提交成功后把这一轮记进历史。"""
        if text and (not self.history or self.history[-1] != text):
            self.history.append(text)
        self._history_index = None

    # -- 粘贴 ----------------------------------------------------------
    def paste(self, text: str) -> None:
        self._completing = False
        clean = text.replace("\r\n", "\n").replace("\r", "\n")
        clean = "".join(ch for ch in clean if ch == "\n" or ch >= " " or ch == "\t")
        clean = clean.replace("\t", "    ")
        lines = clean.split("\n")
        if len(lines) > LARGE_PASTE_LINES or len(clean) > LARGE_PASTE_CHARS:
            self.paste_counter += 1
            self.pastes[self.paste_counter] = clean
            marker = (
                f"[paste #{self.paste_counter} +{len(lines)} lines]"
                if len(lines) > LARGE_PASTE_LINES
                else f"[paste #{self.paste_counter} {len(clean)} chars]"
            )
            self._insert(marker)
        else:
            self._insert(clean)
        self._completing = False

    # -- 补全 ----------------------------------------------------------
    def _candidates(self) -> list[Completion]:
        if not self.completion_enabled:
            return []
        line = self.lines[self.row]
        # 补全循环期间用最初的前缀筛选，否则第一次补全后候选就只剩它自己了
        prefix = self._complete_prefix if self._completing and self._complete_prefix is not None else line
        if not prefix.startswith("/") or " " in prefix:
            return []
        return [c for c in self.commands if c.name.startswith(prefix)]

    def _complete(self) -> str:
        if not self._completing:
            self._complete_prefix = self.lines[self.row]
            self._cycle = 0
            self._completing = True
        else:
            self._cycle += 1
        candidates = self._candidates()
        if not candidates:
            self._completing = False
            return "changed"
        self._cycle %= len(candidates)
        self.lines[self.row] = candidates[self._cycle].name
        self.col = len(self.lines[self.row])
        return "changed"

    def _complete_back(self) -> str:
        if not self._completing:
            self._complete_prefix = self.lines[self.row]
            self._cycle = 0
            self._completing = True
        else:
            self._cycle -= 1
        candidates = self._candidates()
        if not candidates:
            self._completing = False
            return "changed"
        self._cycle %= len(candidates)
        self.lines[self.row] = candidates[self._cycle].name
        self.col = len(self.lines[self.row])
        return "changed"

    # -- 渲染 ----------------------------------------------------------
    def _max_visible(self) -> int:
        rows = max(1, self._rows_provider())
        # 至少给转录区 1 行、状态行 1 行；上下边框各占 1 行。
        # 之所以在这里就卡住高度，是因为 App 一旦发现 dock 超过可用行就会从**末尾**截，
        # 而末尾正好是下边框——那就会出现“上下横线消失”。
        room = max(3, rows - 3)
        return max(1, min(MAX_VISIBLE_LINES, int(rows * 0.3) or 1, room - 2))

    def _layout(self, width: int) -> tuple[list[tuple[int, int, str]], dict[tuple[int, int], tuple[int, int]]]:
        """把逻辑行拆成可视行。返回 (rows, 位置表)。"""
        rows: list[tuple[int, int, str]] = []
        positions: dict[tuple[int, int], tuple[int, int]] = {}
        for line_index, line in enumerate(self.lines):
            if not line:
                rows.append((line_index, 0, ""))
                positions[(line_index, 0)] = (len(rows) - 1, 0)
                continue
            start = 0
            column = 0
            chunk: list[str] = []
            for char_index, char in enumerate(line):
                char_w = char_width(char)
                if column + char_w > width and chunk:
                    rows.append((line_index, start, "".join(chunk)))
                    start = char_index
                    column = 0
                    chunk = []
                positions[(line_index, char_index)] = (len(rows), column)
                chunk.append(char)
                column += char_w
            rows.append((line_index, start, "".join(chunk)))
            positions[(line_index, len(line))] = (len(rows) - 1, column)
        return rows, positions

    def render(self, width: int) -> list[str]:
        padding = 1
        inner = max(1, width - padding * 2)
        # 末列留给光标单元：否则光标落在行尾时会把整行顶宽 1 列
        layout_width = max(1, inner - 1)
        rows, positions = self._layout(layout_width)
        cursor_visual, cursor_x = positions.get((self.row, self.col), (0, 0))

        max_visible = self._max_visible()
        self.max_visible = max_visible
        if cursor_visual < self._scroll:
            self._scroll = cursor_visual
        elif cursor_visual >= self._scroll + max_visible:
            self._scroll = cursor_visual - max_visible + 1
        self._scroll = max(0, min(self._scroll, max(0, len(rows) - max_visible)))

        visible = rows[self._scroll : self._scroll + max_visible]
        hidden_above = self._scroll
        hidden_below = max(0, len(rows) - self._scroll - len(visible))

        out: list[str] = [self._top_border(width, hidden_above)]
        for offset, (line_index, start, text) in enumerate(visible):
            body = text
            if line_index == self.row and self._scroll + offset == cursor_visual:
                body = self._with_cursor(text, cursor_x)
            pad = " " * max(0, inner - visible_width(body))
            out.append(" " * padding + body + pad + " " * padding)
        out.append(self._border(width, "↓", hidden_below))

        self._last_cursor = (1 + cursor_visual - self._scroll, padding + cursor_x)
        # 补全列表只能在剩余行里画，不能把输入框顶出屏幕（否则底边框会被截掉）
        room = max(3, self._rows_provider() - 3) - len(out)
        if room > 0:
            out.extend(self._render_completion(width)[:room])
        return out

    def _top_border(self, width: int, hidden: int) -> str:
        """上边框：生成中有活动指示就把它拼进去，否则退回普通的 `↑ N more` 边框。"""
        if self.activity is None:
            return self._border(width, "↑", hidden)
        return self._activity_border(width, hidden)

    def _border(self, width: int, arrow: str, hidden: int) -> str:
        """`↑/↓ N more` 居中（与 pi 的 `createScrollBorder` 一致）。"""
        width = max(1, width)
        if hidden <= 0:
            return self._paint("─" * width)
        label = f" {arrow} {hidden} more "
        label_width = visible_width(label)
        if label_width + 2 > width:
            # 连标签都放不下：整条纯填充，不显示半截
            return self._paint("─" * width)
        left = (width - label_width) // 2
        right = width - left - label_width
        if self.editing:
            return self._paint("─" * left + label + "─" * right)
        return "─" * left + console.colorize(label, console.CYAN) + "─" * right

    def _activity_border(self, width: int, hidden: int) -> str:
        """`── ⠋ 思考中 ────────`，排版照搬 pi 的 `CustomEditor.renderTopBorder`。

        两条规则原样移植：

        1. 状态永远贴在左端，`↑ N more` **居中**在它右边的剩余段里；
        2. 挤不下时先把状态降级成"只剩转圈"（pi 的 `renderSpinnerInBorder`），再窄
           就只留 `── ` + 状态 + 补满，最后连 `── ` 都丢掉。

        与 pi 的唯一差异：pi 先用 `width - 5` 把状态文字截断再拼，这里改成"整段放得下
        就用整段，否则退成转圈"——汉字被从字中间切开比丢掉整段更难看。
        """
        width = max(1, width)
        activity = self.activity
        if activity is None:   # 只有 `_top_border` 会走到这里，防手滑
            return self._border(width, "↑", hidden)
        spinner = activity.frame(self._clock())
        full = f"{spinner} {activity.label}"
        status, status_width = full, visible_width(full)
        overflow = f" ↑ {hidden} more " if hidden > 0 else None
        overflow_width = visible_width(overflow) if overflow is not None else 0
        # 居中位置只由宽度决定，与底下写了什么无关（pi 用 floor）
        overflow_start = max(0, (width - overflow_width) // 2)

        def fits_overflow() -> bool:
            # 闭包读的是上面的 status_width，降级后调用会看到新值
            return bool(
                overflow is not None
                and overflow_width + 2 <= width
                and overflow_start - (3 + status_width + 1) >= 1
            )

        if overflow is not None and not fits_overflow():
            status, status_width = spinner, visible_width(spinner)
        if fits_overflow():
            left_block = 3 + status_width + 1   # "── " + 状态 + 一个空格
            middle = "─" * max(0, overflow_start - left_block)
            tail = "─" * max(0, width - overflow_start - overflow_width)
            return (
                self._paint("── ")
                + self._status(status)
                + self._paint(" " + middle)
                + _overflow_label(overflow or "")
                + self._paint(tail)
            )
        if width >= status_width + 5:
            pad = "─" * (width - status_width - 4)
            return self._paint("── ") + self._status(status) + self._paint(" " + pad)
        # 最窄：只剩转圈，前缀最多 3 格（pi 的 prefixWidth）
        status, status_width = spinner, visible_width(spinner)
        prefix = min(3, max(0, width - status_width))
        rest = "─" * max(0, width - prefix - status_width)
        return self._paint("─" * prefix) + self._status(status) + self._paint(rest)

    def _paint(self, text: str) -> str:
        """边框字符本身：编辑模式整条亮蓝，平时不着色。"""
        return f"{console.BRIGHT_BLUE}{text}{console.RESET}" if self.editing else text

    def _status(self, text: str) -> str:
        """活动指示整段走 CYAN（转圈与文字同色）。

        不用 `console.colorize`：它在非 tty（含黄金画面测试）下会直接吞掉转义，
        测不到就成了摆设。理由与 `app._dim()` 相同。
        """
        return f"{console.CYAN}{text}{console.RESET}" if text else ""

    def _with_cursor(self, text: str, column: int) -> str:
        """在 column 处插入一个反显单元：盖住该字符，行尾就补一个空格。"""
        before_chars: list[str] = []
        used = 0
        index = 0
        while index < len(text):
            char_w = char_width(text[index])
            if used + char_w > column:
                break
            before_chars.append(text[index])
            used += char_w
            index += 1
        before = "".join(before_chars)
        cell = text[index] if index < len(text) else " "
        after = text[index + 1 :] if index < len(text) else ""
        return f"{before}{CURSOR_ON}{cell}{CURSOR_OFF}{after}"

    def _render_completion(self, width: int) -> list[str]:
        candidates = self._candidates() if self._completing else []
        if not candidates:
            return []
        out: list[str] = []
        for index, candidate in enumerate(candidates[:6]):
            mark = "▶ " if index == self._cycle else "  "
            line = f"{mark}{candidate.name}"
            if candidate.description:
                line += f"  {candidate.description}"
            out.append(console.colorize(line[:width], console.DIM if index != self._cycle else console.CYAN))
        return out

    def cursor(self) -> tuple[int, int] | None:
        return self._last_cursor

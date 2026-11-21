# -*- coding: utf-8 -*-
"""浮层列表：会话树与会话列表共用。

画在转录区之上（居中、带边框），**不参与** App 的四段布局 —— 它只是往同一块屏幕缓冲
里写字，所以不会把底下的内容顶走，关掉后也不用重排。

`Panel` 自己只管"选中第几行、滚到哪、按键怎么动"，不做阻塞等待；阻塞由
`TuiUI.choose()` 用一个嵌套小循环实现（见 adapter.py）。这样 `tree.py` / `sessions.py`
里那句 `ui.choose(...)` 依旧是同步调用，调用方一行都不用改。

键位：↑↓ 移动、PgUp/PgDn 翻页、Home/End 首尾、Enter 确认、Esc 关闭；
额外键由调用方通过 `extra_keys` 注入（`/tree` 用 `u` 切换 user-only）。
"""

from __future__ import annotations

from collections.abc import Sequence

from .. import console
from .text import RESET, active_sgr, slice_columns, strip_ansi, truncate, visible_width

PANEL_MIN_WIDTH = 24
PANEL_MAX_WIDTH = 100
PANEL_MAX_HEIGHT = 20
HIGHLIGHT_ON = "\x1b[7m"
HIGHLIGHT_OFF = "\x1b[27m"


class Panel:
    def __init__(
        self,
        title: str,
        rows: Sequence[tuple[str, str]],
        prompt: str,
        extra_keys: dict[str, str] | None = None,
    ) -> None:
        self.title = title
        self.rows = list(rows)
        self.prompt = prompt
        self.extra_keys = extra_keys or {}
        self.selected = 0
        self.scroll = 0
        self.result: str | None = None
        self.cancelled = False

    # -- 状态 ----------------------------------------------------------
    @property
    def done(self) -> bool:
        return self.result is not None or self.cancelled

    def _clamp(self) -> None:
        if not self.rows:
            self.selected = 0
            return
        self.selected = max(0, min(len(self.rows) - 1, self.selected))

    # -- 按键 ----------------------------------------------------------
    def handle(self, name: str) -> bool:
        """返回 True 表示浮层该关闭了。"""
        page = max(1, self._visible_rows() - 1)
        if name == "up":
            self.selected -= 1
        elif name == "down":
            self.selected += 1
        elif name == "pgup":
            self.selected -= page
        elif name == "pgdn":
            self.selected += page
        elif name == "home":
            self.selected = 0
        elif name == "end":
            self.selected = len(self.rows) - 1
        elif name == "enter":
            if self.rows:
                self.result = self.rows[self.selected][0]
            else:
                self.cancelled = True
            return True
        elif name in {"esc", "ctrl+c"}:
            self.cancelled = True
            return True
        elif name in self.extra_keys:
            self.result = self.extra_keys[name]
            return True
        else:
            return False
        self._clamp()
        return False

    # -- 渲染 ----------------------------------------------------------
    def _visible_rows(self) -> int:
        return max(1, min(PANEL_MAX_HEIGHT, len(self.rows) or 1))

    def size(self, width: int, height: int) -> tuple[int, int]:
        panel_width = max(PANEL_MIN_WIDTH, min(PANEL_MAX_WIDTH, width - 4, width))
        panel_width = min(panel_width, max(4, width))
        visible = self._visible_rows()
        # 上下边框 + 标题 + 提示共 4 行；再用 height-1 留一行余量，
        # 保证浮层永远不会占满整个传入区域（小终端里那会把上下文顶到看不见）
        panel_height = min(max(4, height - 1), visible + 4)
        return panel_width, max(4, panel_height)

    def render(self, width: int, height: int) -> list[str]:
        panel_width, panel_height = self.size(width, height)
        inner = panel_width - 2
        visible = max(1, panel_height - 4)
        # 让选中行留在可视范围内
        if self.selected < self.scroll:
            self.scroll = self.selected
        elif self.selected >= self.scroll + visible:
            self.scroll = self.selected - visible + 1
        self.scroll = max(0, min(self.scroll, max(0, len(self.rows) - visible)))

        lines: list[str] = []
        lines.append(self._border(panel_width, self.title, "┐", "┌", "─"))
        for offset in range(visible):
            index = self.scroll + offset
            if index < len(self.rows):
                text = truncate(self.rows[index][1], inner, "")
                if index == self.selected:
                    # 选中行先剥掉全部颜色再反显：树行的缩进和连接符是单独的 SGR 段，
                    # 里面夹着的 `\x1b[0m` 会把反显一起复位，导致只有一部分行被高亮。
                    text = strip_ansi(text)
                text = text + " " * max(0, inner - visible_width(text))
                if index == self.selected:
                    text = f"{HIGHLIGHT_ON}{text}{HIGHLIGHT_OFF}"
            else:
                text = " " * inner
            lines.append("│" + text + "│")

        position = f"{self.selected + 1}/{len(self.rows)}" if self.rows else "0/0"
        hint = self.prompt.rstrip(" >")
        footer = f"↑↓ Enter Esc · {hint}" if hint else "↑↓ Enter Esc"
        lines.append(self._border(panel_width, footer, "┘", "└", "─", right=position))
        return lines

    def _border(self, width: int, label: str, right_corner: str, left_corner: str, fill: str, right: str = "") -> str:
        room = max(0, width - 2 - visible_width(right))
        text = truncate(label, room, "…")
        text = text + fill * max(0, room - visible_width(text))
        return f"{left_corner}{text}{right}{right_corner}"

    def composite(self, screen_lines: list[str], width: int, height: int) -> list[str]:
        """把浮层盖到屏幕缓冲上（在给定高度内居中），返回新的行列表。

        `height` 传的是**转录区**高度，不是整屏 —— 浮层不该压到状态行和输入区。
        """
        panel_lines = self.render(width, height)
        panel_width = max(visible_width(line) for line in panel_lines) if panel_lines else 0
        top = max(0, (height - len(panel_lines)) // 2)
        left = max(0, (width - panel_width) // 2)
        result = list(screen_lines)
        for offset, line in enumerate(panel_lines):
            row = top + offset
            if row >= len(result):
                break
            base = result[row]
            before = slice_columns(base, 0, left)
            before += " " * max(0, left - visible_width(before))
            after_start = left + visible_width(line)
            after = slice_columns(base, after_start, max(0, width - after_start))
            # 关键：用 RESET 把背景行的样式隔断，否则 `\x1b[2m` 之类的属性会漏进浮窗，
            # 让浮窗里的字变成深色；右侧再贴回背景行原本生效的样式。
            carry = active_sgr(before)
            result[row] = f"{before}{RESET}{line}{RESET}{carry}{after}"
        return result


def centered_hint(text: str) -> str:
    return console.colorize(text, console.DIM)

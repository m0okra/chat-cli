# -*- coding: utf-8 -*-
"""应用外壳：四段布局 + 一帧的渲染 + 帧循环。

布局是**写死的四段**（不做通用 flexbox）：

    ┌ transcript（吃剩余高度，可滚动，最右 1 列滚动条）┐
    │ …                                                │
    │ ↓ 点击移动至最下 · Ctrl+End  ← 滚离底部时出现在最后一行
    ├──────────────────────────────────────────────────┤
    │ dock：输入区（含上下边框，高度自适应）             │
    ├──────────────────────────────────────────────────┤
    │ 状态行（1 行，贴屏幕最后一行；左+中 DIM）          │
    └──────────────────────────────────────────────────┘

浮层（会话树、会话列表）不在这里：`Panel` 画进同一块屏幕缓冲，由 `App` 在帧末叠加。
这样浮层不需要知道布局，也不会把底下的内容顶走。

`App` 只管"给定状态画一帧"，按键与线程在 M3 的输入层里，两边通过 `request_render()`
和几个公开方法（`scroll_by` / `scroll_to_bottom` / `flash`）通信。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Protocol

from .. import console
from .screen import Screen
from .terminal import Terminal
from .text import (
    RESET,
    char_width,
    cover_columns,
    iter_tokens,
    slice_cells,
    strip_ansi,
    truncate,
    visible_width,
)
from .transcript import Transcript

SCROLLBAR_THUMB = "┃"
SCROLLBAR_THUMB_ACTIVE = "█"
SCROLLBAR_TRACK = "│"
JUMP_LABEL = "↓ 点击移动至最下 · Ctrl+End"
INVERSE_ON = "\x1b[7m"
INVERSE_OFF = "\x1b[27m"
FLASH_SECONDS = 3.0


@dataclass
class StatusInfo:
    """状态行内容。窄屏时按 left → middle → right 的顺序丢弃。"""

    left: str = ""
    middle: str = ""
    right: str = ""


class Dock(Protocol):
    """屏幕底部那块可交互区域（输入区）。

    `animation_frame()` 是**可选**的：返回当前动画帧号（无动画返回 None）。App 用
    `getattr` 探测，所以实现的 dock 不带它也能跑（`NullDock` 与测试里的假 dock 就是）。
    """

    def render(self, width: int) -> list[str]:
        """返回含上下边框的整块行，高度由自己决定。"""

    def cursor(self) -> tuple[int, int] | None:
        """相对本块顶部的 (row, col)；None 表示不显示光标。"""


class NullDock:
    """M3 之前/极端退化时用的占位输入区：一条边框 + 一行文本。"""

    def __init__(self) -> None:
        self.text = ""

    def set_text(self, text: str) -> None:
        self.text = text

    def render(self, width: int) -> list[str]:
        rule = "─" * max(1, width)
        body = truncate("> " + self.text, max(1, width))
        return [rule, body, rule]

    def cursor(self) -> tuple[int, int] | None:
        return 1, min(1 + 2 + visible_width(self.text), 79)


class App:
    def __init__(
        self,
        terminal: Terminal,
        transcript: Transcript,
        dock: Dock,
        *,
        tick_seconds: float = 1 / 60,
    ) -> None:
        self.terminal = terminal
        self.screen = Screen(terminal)
        self.transcript = transcript
        self.dock = dock
        self.tick_seconds = tick_seconds
        self.top = 0
        self.follow = True
        self.status = StatusInfo()
        self.running = False
        self._flash: str | None = None
        self._flash_until = 0.0
        self._dirty = True
        self._scrollbar_chars: list[str] = []
        self.scrollbar_height = 0
        self.scrollbar_hover = False
        self.panel = None
        # 选区：坐标是“所在区域的绝对行列”，列按显示列算
        self.sel_area = "transcript"   # transcript | dock
        self.sel_anchor: tuple[int, int] | None = None
        self.sel_focus: tuple[int, int] | None = None
        self.sel_drag_edge = 0          # -1 顶部 / +1 底部 / 0 不在边缘
        self._scrollbar_drag = False
        self._scrollbar_grab = 0
        self._dock_lines: list[str] = []
        self._jump_rect: tuple[int, int, int] | None = None
        # 上一帧画出去时 dock 的动画帧号；帧号变了才重绘（转圈用）
        self._anim_frame: int | None = None
        self.last_frame_ms = 0.0

    # -- 外部操作 ------------------------------------------------------
    @property
    def dirty(self) -> bool:
        """这一帧要不要重画。

        除了“有人改了内容”，还包括“dock 的动画帧号变了”：转圈不是内容变化，没有它
        点亮 dirty，帧循环就永远不会为了换一个字形而重绘。判据用帧号而不是“距上次
        重绘是否满 80ms”，这样既不重复 80ms 这个常数，也不会画出重复/跳帧的字形。
        """
        if self._dirty:
            return True
        frame = self.animation_frame()
        return frame is not None and frame != self._anim_frame

    def animation_frame(self) -> int | None:
        """dock 的当前动画帧号；没有 dock 动画或 dock 不支持则 None。"""
        getter = getattr(self.dock, "animation_frame", None)
        return None if getter is None else getter()

    def flash_active(self) -> bool:
        return bool(self._flash) and time.monotonic() < self._flash_until

    def request_render(self) -> None:
        self._dirty = True

    def flash(self, text: str) -> None:
        self._flash = text
        self._flash_until = time.monotonic() + FLASH_SECONDS
        self.request_render()

    def scroll_by(self, lines: int) -> None:
        total = self.transcript.height(self._body_width())
        visible = self._transcript_height()
        max_top = max(0, total - visible)
        base = max_top if self.follow else self.top
        new_top = max(0, min(max_top, base + lines))
        self.follow = new_top >= max_top
        self.top = max_top if self.follow else new_top
        self.request_render()

    def scroll_to_bottom(self) -> None:
        self.follow = True
        self.request_render()

    def scroll_to_top(self) -> None:
        self.follow = False
        self.top = 0
        self.request_render()

    def scroll_to_line(self, line: int) -> None:
        """把第 line 行顶到转录区顶部（靠近末尾时自动夹到底部）。"""
        total = self.transcript.height(self._body_width())
        visible = self._transcript_height()
        max_top = max(0, total - visible)
        self.top = max(0, min(max_top, line))
        self.follow = self.top >= max_top
        self.request_render()

    def scroll_page(self, direction: int) -> None:
        """整页滚动，留 2 行重叠，方便接着读。"""
        page = max(1, self._transcript_height() - 2)
        self.scroll_by(direction * page)

    # -- 选区 ----------------------------------------------------------
    def content_point(self, row: int, col: int) -> tuple[int, int]:
        """把区域相对坐标转成（行, 列），列按显示列并限制在正文宽度内。"""
        line = max(0, row) if self.sel_area == "dock" else self.top + max(0, row)
        return line, max(0, min(col, self._body_width() - 1))

    def begin_selection(self, row: int, col: int, *, area: str = "transcript") -> None:
        self.sel_area = area
        point = self.content_point(row, col)
        self.sel_anchor = point
        self.sel_focus = point
        self.sel_drag_edge = 0
        self.request_render()

    def update_selection(self, row: int, col: int, *, in_transcript: bool = True) -> None:
        if self.sel_anchor is None:
            return
        self.sel_focus = self.content_point(row, col)
        if self.sel_area != "transcript":
            self.sel_drag_edge = 0
            self.request_render()
            return
        transcript_h = self._transcript_height()
        if in_transcript and row <= 0:
            self.sel_drag_edge = -1
        elif in_transcript and row >= transcript_h - 1:
            self.sel_drag_edge = 1
        else:
            self.sel_drag_edge = 0
        self.request_render()

    def end_selection(self) -> str | None:
        """结束拖选，返回选中文本（没有选中则 None）。选区高亮保留。"""
        self.sel_drag_edge = 0
        return self.selection_text()

    def clear_selection(self) -> None:
        self.sel_anchor = None
        self.sel_focus = None
        self.sel_drag_edge = 0
        self.request_render()

    # -- 跳转标记 ------------------------------------------------------
    def jump_label_hit(self, row: int, col: int) -> bool:
        if self._jump_rect is None:
            return False
        label_row, start_col, end_col = self._jump_rect
        return row == label_row and start_col <= col <= end_col

    def has_selection(self) -> bool:
        return self.sel_anchor is not None and self.selection_text() is not None

    def selection_range(self) -> tuple[tuple[int, int], tuple[int, int]] | None:
        if self.sel_anchor is None or self.sel_focus is None:
            return None
        first, second = sorted([self.sel_anchor, self.sel_focus])
        if first == second:
            return None
        return first, second

    def selection_text(self) -> str | None:
        span = self.selection_range()
        if span is None:
            return None
        (start_line, start_col), (end_line, end_col) = span
        width = self._body_width()
        if self.sel_area == "dock":
            lines = self._dock_lines[start_line : end_line + 1]
        else:
            lines = self.transcript.window(width, start_line, end_line - start_line + 1)
        pieces: list[str] = []
        last = len(lines) - 1
        for index, line in enumerate(lines):
            if index == 0 and index == last:
                piece = slice_cells(line, start_col, end_col + 1)
            elif index == 0:
                piece = slice_cells(line, start_col, width)
            elif index == last:
                piece = slice_cells(line, 0, end_col + 1)
            else:
                piece = line
            pieces.append(strip_ansi(piece).rstrip())
        text = "\n".join(pieces).strip("\n")
        return text or None

    def tick_autoscroll(self, lines: int = 1) -> None:
        """拖选到边缘时由帧循环调用，一次滚一行。"""
        if self.sel_drag_edge != 0:
            self.scroll_by(self.sel_drag_edge * lines)

    # -- 双击复制 ------------------------------------------------------
    def copy_at_row(self, row: int) -> tuple[str, str] | None:
        """屏幕行（转录区相对）→ 所在段的 (段名, 原文)；不是消息正文行则 None。

        只认转录区：输入区、状态行、滚动条那一列都不在调用方的判定范围内。
        """
        if row < 0 or row >= self._transcript_height():
            return None
        return self.transcript.copy_at(self.top + row, self._body_width())

    # -- 滚动条 --------------------------------------------------------
    def scrollbar_geometry(self) -> tuple[int, int, int, int, int] | None:
        """返回 (column, track_top, track_height, thumb_top, thumb_height)，无滚动条则 None。"""
        total = self.transcript.height(self._body_width())
        transcript_h = self._transcript_height()
        if total <= transcript_h or transcript_h <= 0:
            return None
        thumb_h = max(2, min(transcript_h, round(transcript_h * transcript_h / max(1, total))))
        max_top = max(0, total - transcript_h)
        offset = 0 if max_top == 0 else round(self.top / max_top * (transcript_h - thumb_h))
        return self.screen.width - 1, 0, transcript_h, offset, thumb_h

    def scrollbar_press(self, row: int) -> None:
        geometry = self.scrollbar_geometry()
        if geometry is None:
            return
        _column, _top, track, thumb_top, thumb_h = geometry
        if thumb_top <= row < thumb_top + thumb_h:
            self._scrollbar_drag = True
            self._scrollbar_grab = row - thumb_top
            return
        # 点轨道：往那个方向翻一页
        self.scroll_page(1 if row > thumb_top else -1)

    def scrollbar_drag(self, row: int) -> None:
        if not self._scrollbar_drag:
            return
        geometry = self.scrollbar_geometry()
        if geometry is None:
            return
        _column, _top, track, _thumb_top, thumb_h = geometry
        span = track - thumb_h
        if span <= 0:
            return
        offset = max(0, min(span, row - self._scrollbar_grab))
        total = self.transcript.height(self._body_width())
        max_top = max(0, total - track)
        self.follow = offset >= span
        self.top = 0 if span == 0 else round(offset / span * max_top)
        self.request_render()

    def scrollbar_release(self) -> None:
        self._scrollbar_drag = False

    def update_scrollbar_hover(self, x: int, y: int) -> None:
        """指针移动时更新悬停状态。

        只有指针落在滚动条那一列、且纵向在轨道内才算悬停；拖动滑块期间强制保持激活，
        否则指针一离开那一列，滑块就在手里变细了。悬停只改滑块的字形（┃ → █），
        轨道与正文排版宽度都不变。
        """
        if self._scrollbar_drag:
            hover = True
        else:
            geometry = self.scrollbar_geometry()
            hover = bool(
                geometry is not None
                and x == geometry[0]
                and geometry[1] <= y < geometry[1] + geometry[2]
            )
        if hover != self.scrollbar_hover:
            self.scrollbar_hover = hover
            self.request_render()

    # -- 布局 ----------------------------------------------------------
    def _body_width(self) -> int:
        """转录区的排版宽度：**总是**给滚动条留最右一列。

        滚动条按需出现，但排版宽度不能跟着变 —— 否则一出现滚动条，所有段落都要重排，
        还会因“先按 80 列折行、再截到 79 列”而丢掉每行最后一个字。
        代价是一列空白，远小于重排与丢字的代价。
        """
        return max(1, self.screen.width - 1)

    def _transcript_height(self) -> int:
        return max(1, self.screen.height - self._dock_height() - 1)

    def _dock_height(self) -> int:
        lines = self.dock.render(self.screen.width)
        return max(1, len(lines))

    # -- 一帧 ----------------------------------------------------------
    def render_frame(self) -> None:
        started = time.perf_counter()
        resized = self.screen.begin()
        width, height = self.screen.width, self.screen.height
        if resized:
            self._dirty = True

        dock_lines = self.dock.render(width)
        anim_frame = self.animation_frame()
        status_line = self._compose_status(width)
        dock_h = min(max(1, len(dock_lines)), max(1, height - 2))
        transcript_h = max(1, height - dock_h - 1)
        if transcript_h + dock_h + 1 > height:  # 屏幕太矮：先砍输入区，状态行恒占最后一行
            dock_h = max(0, height - transcript_h - 1)
            transcript_h = max(1, height - dock_h - 1)

        body_width = self._body_width()
        total = self.transcript.height(body_width)
        max_top = max(0, total - transcript_h)
        self.top = max_top if self.follow else max(0, min(self.top, max_top))
        visible = self.transcript.window(body_width, self.top, transcript_h)

        scrollbar = total > transcript_h
        if not scrollbar or self.panel is not None:
            self.scrollbar_hover = False

        span = self.selection_range()
        self.scrollbar_height = transcript_h
        transcript_span = span if self.sel_area == "transcript" else None
        dock_span = span if self.sel_area == "dock" else None
        self._jump_rect = None

        for row in range(transcript_h):
            text = visible[row] if row < len(visible) else ""
            text = truncate(text, max(1, body_width))
            if transcript_span is not None:
                text = self._highlight_row(text, self.top + row, transcript_span, body_width)
            self.screen.put(row, text)

        if scrollbar:
            self._draw_scrollbar(transcript_h, total)

        if not self.follow and total > transcript_h:
            self._draw_jump_label(transcript_h, body_width)
            if scrollbar:  # 跳转标记是整行重画，别把滚动条那一列抹掉
                row = transcript_h - 1
                self._put_at(row, width - 1, self._scrollbar_chars[row])

        self._dock_lines = list(dock_lines[:dock_h])
        for offset, line in enumerate(self._dock_lines):
            text = truncate(line, width)
            if dock_span is not None:
                text = self._highlight_row(text, offset, dock_span, width)
            self.screen.put(transcript_h + offset, text)

        # 状态行固定在最后一行：夹在转录区和输入区中间会把「刚说的话」和「正要打的字」隔开
        self.screen.put(height - 1, status_line)

        cursor = self.dock.cursor()
        if self.panel is not None:
            # 只盖在**转录区**上：盖到状态行/输入区就会把输入框的上下横线吃掉，
            # 小终端 + 长树时特别明显。
            self.screen.replace(self.panel.composite(self.screen.lines, width, transcript_h))
            cursor = None
        absolute = None
        if cursor is not None:
            row, col = cursor
            absolute = (transcript_h + row, col)
        self.screen.flush(absolute)

        self._dirty = False
        self._anim_frame = anim_frame
        self.last_frame_ms = (time.perf_counter() - started) * 1000

    def _highlight_row(
        self, text: str, line: int, span: tuple[tuple[int, int], tuple[int, int]], width: int
    ) -> str:
        """把选区覆盖到的列包成反显。

        **逐 token 走一遍**，而不是“前段 + 选中段 + 后段”三段拼接：选中段用的是重叠语义
        （双宽字被碰一下列就整个算选中），它的起始列可能小于 `low`、宽度也可能大于
        `high - low`。早先拿 `low + 宽度(选中段)` 去算后段的起点，会把夹在中间的那个字符
        整段跳过 —— 表现就是“选区右端少了一个字 / 选区右边的第一个字消失”。

        行内自带的 `\x1b[0m` 会把反显一起复位，所以每遇到一个复位序列且仍在选区内，
        就补一次反显。
        """
        (start_line, start_col), (end_line, end_col) = span
        if line < start_line or line > end_line:
            return text
        low = start_col if line == start_line else 0
        high = end_col + 1 if line == end_line else width
        if high <= low:
            return text

        out: list[str] = []
        column = 0
        inside = False
        for kind, value in iter_tokens(text):
            if kind == "ansi":
                out.append(value)
                if inside and value in {"\x1b[0m", "\x1b[m"}:
                    out.append(INVERSE_ON)
                continue
            char_w = char_width(value)
            covered = column + char_w > low and column < high
            if covered != inside:
                out.append(INVERSE_ON if covered else INVERSE_OFF)
                inside = covered
            out.append(value)
            column += char_w
        if inside:
            out.append(INVERSE_OFF)
        return "".join(out)

    def transcript_height(self) -> int:
        return self._transcript_height()

    def _draw_scrollbar(self, transcript_h: int, total: int) -> None:
        column = self.screen.width - 1
        track = transcript_h
        thumb_h = max(2, min(track, round(track * track / max(1, total))))
        max_top = max(0, total - transcript_h)
        offset = 0 if max_top == 0 else round(self.top / max_top * (track - thumb_h))
        self._scrollbar_chars = []
        for row in range(track):
            in_thumb = offset <= row < offset + thumb_h
            if in_thumb:
                char = SCROLLBAR_THUMB_ACTIVE if self.scrollbar_hover else SCROLLBAR_THUMB
            else:
                char = SCROLLBAR_TRACK
            # 整条滚动条都压暗，悬停只把滑块换成整格实心块（视觉上变粗），轨道不变
            cell = _dim(char)
            self._scrollbar_chars.append(cell)
            self._put_at(row, column, cell)

    def _draw_jump_label(self, transcript_h: int, body_width: int) -> None:
        """把跳转标记盖在转录区最后一行上。

        位置只由 `body_width` 与标记宽度决定，与底下写了什么无关；标记边界上被切开的
        双宽字整个隐藏（交给 `cover_columns`），所以前面是全角字时标记也不会挪位。
        """
        label = JUMP_LABEL
        # 提示本身压暗；INVERSE 放外层，DIM 不泄漏到左侧背景
        patch = f"{INVERSE_ON}{_dim(f' {label} ')}{INVERSE_OFF}"
        patch_width = visible_width(patch)
        if patch_width > body_width:
            return   # 放不下就整个不画：截一半的 Ctrl+End 比没有更难看
        start = max(0, (body_width - patch_width) // 2)
        row = transcript_h - 1
        self._jump_rect = (row, start, start + patch_width - 1)
        base = self.screen.lines[row] if row < len(self.screen.lines) else ""
        self.screen.put(row, truncate(cover_columns(base, start, patch), self.screen.width))

    def _put_at(self, row: int, column: int, char: str) -> None:
        base = self.screen.lines[row] if row < len(self.screen.lines) else ""
        # 不能按字符串下标改：左边可能含 ANSI 序列，必须按可见列盖
        self.screen.put(row, truncate(cover_columns(base, column, char), self.screen.width))

    def _compose_status(self, width: int) -> str:
        """拼状态行。**只有左+中走 DIM**，右侧那格保持默认亮度。

        右格是整行里唯一会变的东西（flash ／ 编辑模式），压暗它等于把反馈藏进背景；
        左+中是常量信息，压暗才让整行退成页脚。DIM 写死不跟 `console.colorize` 走——
        那个在非 tty（含黄金画面测试）下会直接吞掉颜色码，测不到就成了摆设。
        """
        flash = self._flash if self.flash_active() else None
        if self._flash and flash is None:
            self._flash = None
        info = self.status
        right = flash or info.right

        left, middle = info.left, info.middle
        static = left
        if middle:
            gap = 1 if left else 0
            room = width - visible_width(left) - gap
            if visible_width(middle) <= room:
                static = left + " " * gap + middle
        right_width = visible_width(right)
        if right and right_width < width:
            fill = width - visible_width(static) - right_width
            if fill >= 1:
                return truncate(_dim(static) + " " * fill + right, width)
            if middle:  # 挤不下就丢掉中段再试
                static = left
                fill = width - visible_width(static) - right_width
                return truncate(_dim(static) + " " * max(1, fill) + right, width)
        return truncate(_dim(static), width)


def _dim(text: str) -> str:
    """把常量信息包成 DIM；空串不加样式（否则每帧白写一对转义）。"""
    return f"{console.DIM}{text}{RESET}" if text else ""

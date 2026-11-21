# -*- coding: utf-8 -*-
"""屏幕缓冲与行差分。

组件不直接写终端：每一帧往里 `put(row, text)`，帧末 `flush(cursor)` 统一做差分并
一次性写出。这样有三个好处：

1. **稳态零闪烁**：没变化的行一个字节都不写；所有写入包在 `\\x1b[?2026h/l`（同步
   输出）里，终端一次性切换，不会看到半帧。
2. **组件不关心"上一帧是什么"**：它们只描述"这一帧第 N 行应该长什么样"。
3. **可以断言**：`lines` 就是"用户看到的屏幕"，`FakeTerminal` 能把它还原成字符网格。

坐标一律 0 起、行在前。每行写入前发 `\\x1b[2K` 擦除，所以**不需要补空格到满宽**，
只截断不补齐 —— 少算一遍宽度，也少写一堆空格。
"""

from __future__ import annotations

from .terminal import SYNC_OFF, SYNC_ON, CURSOR_HIDE, CURSOR_SHOW, Terminal
from .text import RESET, truncate, visible_width


class Screen:
    def __init__(self, terminal: Terminal) -> None:
        self.terminal = terminal
        self.width, self.height = terminal.size()
        self._lines: list[str] = [""] * self.height
        self._previous: list[str] | None = None
        self._cursor: tuple[int, int] | None = None
        self.frames = 0
        self.written_rows = 0

    # -- 尺寸 ----------------------------------------------------------
    def begin(self) -> bool:
        """开始一帧。返回 True 表示尺寸变了（调用方需要整体重排）。"""
        terminal = self.terminal
        width, height = terminal.size()
        if (width, height) == (self.width, self.height):
            self._lines = [""] * self.height
            return False
        self.width, self.height = width, height
        self._lines = [""] * self.height
        self._previous = None  # 尺寸变了，差分基准失效
        return True

    # -- 绘制 ----------------------------------------------------------
    def put(self, row: int, text: str) -> None:
        """把第 row 行整行替换为 text（超宽自动截断）。"""
        if not 0 <= row < self.height:
            return
        if text and visible_width(text) > self.width:
            text = truncate(text, self.width)
        self._lines[row] = text

    def fill(self, row: int, char: str = " ") -> None:
        self.put(row, char * self.width)

    def hline(self, row: int, char: str = "─", start: int = 0, length: int | None = None) -> None:
        if not 0 <= row < self.height:
            return
        length = max(0, self.width - start) if length is None else max(0, length)
        if length <= 0:
            return
        self._lines[row] = " " * start + char * length

    def clear(self) -> None:
        self._lines = [""] * self.height

    def replace(self, lines: list[str]) -> None:
        """整块替换（浮层合成用）。"""
        for row, line in enumerate(lines[: self.height]):
            self.put(row, line)

    @property
    def lines(self) -> list[str]:
        return self._lines

    def text(self) -> str:
        return "\n".join(self._lines)

    # -- 输出 ----------------------------------------------------------
    def flush(self, cursor: tuple[int, int] | None = None, *, force: bool = False) -> None:
        """把这一帧写出去。`cursor` 是 (row, col)，None 表示隐藏光标。"""
        previous = self._previous
        full = force or previous is None or len(previous) != self.height
        chunks: list[str] = [SYNC_ON]
        written = 0

        for row, line in enumerate(self._lines):
            # 每行自带复位：样式不跨行，终端回溯时也不会串色
            payload = line + RESET if line else ""
            if not full and previous is not None and previous[row] == payload:
                continue
            chunks.append(f"\x1b[{row + 1};1H\x1b[2K")
            if payload:
                chunks.append(payload)
            written += 1

        if cursor is None:
            chunks.append(CURSOR_HIDE)
        else:
            row, col = cursor
            row = max(0, min(self.height - 1, row))
            col = max(0, min(self.width - 1, col))
            chunks.append(f"\x1b[{row + 1};{col + 1}H")
            chunks.append(CURSOR_SHOW)
            self._cursor = (row, col)

        chunks.append(SYNC_OFF)
        self.terminal.write("".join(chunks))
        self.terminal.flush()

        self._previous = [line + RESET if line else "" for line in self._lines]
        self.frames += 1
        self.written_rows += written

    def invalidate(self) -> None:
        """下一帧整屏重绘（主题变化、模式切换后调用）。"""
        self._previous = None

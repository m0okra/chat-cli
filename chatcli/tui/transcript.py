# -*- coding: utf-8 -*-
"""转录区：消息条目模型 + 按宽度重排 + 增量重建。

## 为什么不是"一个 list[str] 攒到底"

滚动和 resize 都要求"整段文本按当前宽度重排"。如果每帧把所有消息重排一遍，一部长对话
会直接把帧率打死；如果只存**已经换好行**的字符串，resize 之后换行位置就永远错了。

所以按"条目"缓存：每条消息记住自己 `(width, lines)`。宽度不变时 `render()` 直接返回
上次的结果；流式只有最后一条会变，重建也只从最后一条开始，前面全部复用。

## 三种条目

- `MessageEntry`  用户/助手消息。可原地追加（流式），带思考内容与"生成中"光标
- `BlockEntry`    一次性多行块（/help、/params、/system、历史回放）。存**原始串**，
                  渲染时才折行，所以 resize 后依然正确
- `NoticeEntry`   单行提示（导出成功、报错、中断），一行内折行

## 与 plain 模式的对应关系

plain 后端把这些直接 `print` 出去；TUI 后端画在屏幕上。**同一条调用**在两种后端下
语义一致，这是 `ui.py` 那层抽象的全部意义。
"""

from __future__ import annotations

from .. import config, console
from .text import RESET, wrap

STREAM_CURSOR = "▍"


class Entry:
    """转录区的一行/一段。子类只需实现 `_render`。"""

    def __init__(self) -> None:
        self._cache_width: int | None = None
        self._cache_lines: list[str] | None = None

    def invalidate(self) -> None:
        self._cache_lines = None
        self._cache_width = None

    def render(self, width: int) -> list[str]:
        if self._cache_lines is not None and self._cache_width == width:
            return self._cache_lines
        lines = self._render(max(1, width))
        self._cache_width = width
        self._cache_lines = lines
        return lines

    def _render(self, width: int) -> list[str]:  # pragma: no cover - 抽象
        raise NotImplementedError


class MessageEntry(Entry):
    """一条对话消息。流式期间反复 `append()`。"""

    def __init__(self, role: str) -> None:
        super().__init__()
        self.role = role
        self.reasoning: list[str] = []
        self.answer: list[str] = []
        self.streaming = True
        self._dirty = True

    # -- 内容 ----------------------------------------------------------
    def append(self, text: str, reasoning: bool = False) -> None:
        if not text:
            return
        (self.reasoning if reasoning else self.answer).append(text)
        self.invalidate()

    def finish(self) -> None:
        if not self.streaming:
            return
        self.streaming = False
        self.invalidate()

    @property
    def text(self) -> str:
        return "".join(self.answer)

    def _render(self, width: int) -> list[str]:
        prefix = console.colorize("你 > ", console.GREEN) if self.role == "user" else console.colorize("[回答] ", console.GREEN)
        body = "".join(self.answer)
        if self.streaming and self.role != "user":
            body += STREAM_CURSOR
        lines = wrap(prefix + body, width)

        reasoning = "".join(self.reasoning)
        if reasoning and config.SHOW_REASONING:
            head = console.colorize("[思考] ", console.YELLOW) + console.colorize(reasoning, console.DIM)
            return wrap(head, width) + [""] + lines
        return lines


class BlockEntry(Entry):
    """一次性多行块。`text` 可含 ANSI，**不要**预先折行。"""

    def __init__(self, text: str) -> None:
        super().__init__()
        self.text = text

    def _render(self, width: int) -> list[str]:
        return [line + RESET for line in wrap(self.text, width)] or [""]


class NoticeEntry(Entry):
    """一行提示，超宽就折行。"""

    def __init__(self, text: str, color: str = console.DIM) -> None:
        super().__init__()
        self.text = text
        self.color = color

    def _render(self, width: int) -> list[str]:
        return [line + RESET for line in wrap(console.colorize(self.text, self.color), width)] or [""]


class Transcript:
    """条目列表 + 扁平行缓存。

    `_lines` 是全部条目渲染结果的拼接；`_spans[i]` 是第 i 个条目在 `_lines` 里的
    [start, end)。条目变化时只从它开始重建，前面的行原样复用。
    """

    def __init__(self) -> None:
        self.entries: list[Entry] = []
        self._lines: list[str] = []
        self._spans: list[tuple[int, int]] = []
        self._width: int | None = None
        self._dirty_from = 0

    # -- 写入 ----------------------------------------------------------
    def add(self, entry: Entry) -> Entry:
        self.entries.append(entry)
        self._touch(len(self.entries) - 1)
        return entry

    def touch(self, entry: Entry | None = None) -> None:
        """条目内容变了，请重建它之后的行。不传则重建最后一条。"""
        index = len(self.entries) - 1 if entry is None else self.entries.index(entry)
        self._touch(index)

    def _touch(self, index: int) -> None:
        if index < 0:
            return
        self._dirty_from = min(self._dirty_from, index)

    def clear(self) -> None:
        self.entries = []
        self._lines = []
        self._spans = []
        self._dirty_from = 0

    # -- 读取 ----------------------------------------------------------
    def _ensure(self, width: int) -> None:
        if self._width != width:
            self._width = width
            self._lines = []
            self._spans = []
            self._dirty_from = 0
        if self._dirty_from >= len(self.entries):
            return
        start = self._spans[self._dirty_from][0] if self._dirty_from < len(self._spans) else len(self._lines)
        del self._lines[start:]
        del self._spans[self._dirty_from :]
        for entry in self.entries[self._dirty_from :]:
            begin = len(self._lines)
            self._lines.extend(entry.render(width))
            self._spans.append((begin, len(self._lines)))
        self._dirty_from = len(self.entries)

    def height(self, width: int) -> int:
        self._ensure(width)
        return len(self._lines)

    def window(self, width: int, top: int, count: int) -> list[str]:
        """取 [top, top+count) 这些行。只有这一段会被真正画出来。"""
        self._ensure(width)
        if count <= 0:
            return []
        start = max(0, min(top, len(self._lines)))
        return self._lines[start : start + count]

    def all_lines(self, width: int) -> list[str]:
        """整段文本（退出时写回主屏、复制全篇时用）。"""
        self._ensure(width)
        return list(self._lines)
